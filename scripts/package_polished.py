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
    build_baseline_records,
    capture_baseline_context,
    export_polished_db,
    promote_baseline_metadata,
    recover_before_package,
)
from source_snapshot import create_snapshot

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

CSV_FIELDNAMES = [
    "video_id",
    "upload_date",
    "title",
    "duration_sec",
    "source_url",
    "source_txt_rel_path",
    "polished_md_rel_path",
    "status",
    "model_id",
    "input_chars",
    "output_chars",
    "audit_findings",
    "revision_applied",
    "updated_at",
]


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


def make_source_url(group: str, video_id: str) -> str:
    if group.startswith("bili_"):
        m = BILI_PART_RE.match(video_id)
        if m:
            return f"https://www.bilibili.com/video/{m.group(1)}?p={m.group(2)}"
        return f"https://www.bilibili.com/video/{video_id}"
    if group.startswith("yt_"):
        return f"https://www.youtube.com/watch?v={video_id}"
    return ""


def clean_heading_title(raw_title: str | None, fallback_title: str) -> str:
    text = (raw_title or "").strip()
    if text:
        text = DATE_PREFIX_RE.sub("", text, count=1).strip()
        text = TRAILING_ID_RE.sub("", text).strip()
    if not text:
        text = (fallback_title or "").strip()
    return text.replace("\r", " ").replace("\n", " ").strip()


def render_markdown_document(title: str, raw_body: str) -> str:
    body = raw_body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body:
        raise ValueError(f"Empty polished body for title: {title!r}")
    return f"# {title}\n\n{body}\n"


def load_asr_catalog_map(
    repo_root: Path, groups: list[str]
) -> dict[tuple[str, str], list[dict]]:
    mapping: dict[tuple[str, str], list[dict]] = {}
    for grp in groups:
        csv_path = repo_root / "catalog" / f"asr_{grp}.csv"
        if not csv_path.is_file():
            continue
        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                txt_rel = (row.get("txt_rel_path") or "").replace("\\", "/")
                if not txt_rel:
                    continue
                fname = Path(txt_rel).name
                mapping.setdefault((grp, fname), []).append(row)
    return mapping


def query_polish_state(state_db: Path, groups: list[str]) -> tuple[list[dict], str]:
    """Read summary metadata from upstream state.db in a single consistent snapshot."""
    if not state_db.is_file():
        raise FileNotFoundError(f"Polish state database not found: {state_db}")
    placeholders = ",".join("?" for _ in groups)
    uri = f"{state_db.resolve().as_uri()}?mode=ro"
    rows: list[dict] = []
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        try:
            sql = f"""
                SELECT
                    d.id,
                    d.source_group,
                    d.file_name,
                    d.video_id,
                    d.publish_date,
                    d.title,
                    d.char_count,
                    d.status,
                    d.flow_id,
                    d.output_path,
                    d.updated_at,
                    j.model_id,
                    COALESCE(j.total_chunks, 0) AS total_chunks,
                    COALESCE(j.completed_chunks, 0) AS completed_chunks,
                    a.status AS audit_status,
                    COALESCE(a.finding_count, 0) AS audit_findings,
                    COALESCE(a.high_count, 0) AS audit_high,
                    COALESCE(a.medium_count, 0) AS audit_medium,
                    COALESCE(a.low_count, 0) AS audit_low,
                    r.status AS revision_status,
                    COALESCE(r.applied_count, 0) AS revision_applied,
                    COALESCE(r.skipped_count, 0) AS revision_skipped,
                    COALESCE(r.failed_count, 0) AS revision_failed
                FROM documents d
                LEFT JOIN jobs j ON d.job_id = j.id
                LEFT JOIN audits a ON a.id = (
                    SELECT MAX(id) FROM audits WHERE job_id = d.job_id
                )
                LEFT JOIN revisions r ON r.id = (
                    SELECT MAX(id) FROM revisions WHERE job_id = d.job_id
                )
                WHERE d.source_group IN ({placeholders})
                ORDER BY d.source_group ASC, d.file_name ASC, d.id ASC
            """
            for rec in conn.execute(sql, list(groups)):
                row = dict(rec)
                if row["status"] not in ("completed", "completed_with_failures"):
                    raise RuntimeError(
                        f"Unfinished document in polish state.db: id={row['id']} "
                        f"group={row['source_group']} status={row['status']}"
                    )
                if not row.get("output_path"):
                    raise RuntimeError(
                        f"Missing output_path in polish state.db for doc id={row['id']}"
                    )
                rows.append(row)
        finally:
            conn.rollback()
    digest = hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return rows, digest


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


def build_stats_and_catalogs(
    db_rows: list[dict],
    rendered_files: dict[str, Path],
    groups: list[str],
    tag: str,
    repo_root: Path = REPO_ROOT,
) -> tuple[dict[str, list[dict]], dict]:
    catalogs: dict[str, list[dict]] = {}
    group_stats: dict[str, dict] = {}
    all_dates: list[str] = []

    for grp in groups:
        grp_rows = [r for r in db_rows if r["source_group"] == grp]
        grp_rows.sort(
            key=lambda r: (
                r.get("upload_date") or "",
                r.get("polished_md_path") or "",
                r.get("video_id") or "",
            )
        )
        csv_rows: list[dict] = []
        path_counter: Counter[str] = Counter()
        unique_paths: dict[str, dict] = {}
        dates: list[str] = []
        status_counts: Counter[str] = Counter()
        model_counts: Counter[str] = Counter()
        for r in grp_rows:
            md_rel = r["polished_md_path"]
            path_counter[md_rel] += 1
            if r.get("upload_date"):
                dates.append(r["upload_date"])
                all_dates.append(r["upload_date"])
            status_counts[r["status"]] += 1
            if r.get("model_id"):
                model_counts[r["model_id"]] += 1
            if md_rel not in unique_paths:
                unique_paths[md_rel] = {
                    "input_chars": int(r["input_chars"]),
                    "output_chars": int(r["output_chars"]),
                    "output_bytes": int(r["output_bytes"]),
                    "audit_findings": int(r["audit_findings"]),
                    "revision_applied": int(r["revision_applied"]),
                }
            dur = (
                round(float(r["duration_sec"]), 2)
                if r.get("duration_sec") not in (None, "")
                else ""
            )
            csv_rows.append(
                {
                    "video_id": r["video_id"],
                    "upload_date": r.get("upload_date") or "",
                    "title": r["title"],
                    "duration_sec": dur,
                    "source_url": r.get("source_url") or "",
                    "source_txt_rel_path": r.get("source_txt_path") or "",
                    "polished_md_rel_path": md_rel,
                    "status": r["status"],
                    "model_id": r.get("model_id") or "",
                    "input_chars": r["input_chars"],
                    "output_chars": r["output_chars"],
                    "audit_findings": r["audit_findings"],
                    "revision_applied": r["revision_applied"],
                    "updated_at": r.get("updated_at") or "",
                }
            )
        shared_paths = sorted(k for k, v in path_counter.items() if v > 1)
        catalogs[grp] = csv_rows
        group_stats[grp] = {
            "db_records": len(grp_rows),
            "md_files": len(unique_paths),
            "completed_records": status_counts.get("completed", 0),
            "completed_with_failures_records": status_counts.get(
                "completed_with_failures", 0
            ),
            "input_chars": sum(v["input_chars"] for v in unique_paths.values()),
            "output_chars": sum(v["output_chars"] for v in unique_paths.values()),
            "raw_bytes": {
                "md": sum(v["output_bytes"] for v in unique_paths.values()),
            },
            "audit_findings": sum(v["audit_findings"] for v in unique_paths.values()),
            "revision_applied": sum(
                v["revision_applied"] for v in unique_paths.values()
            ),
            "models": dict(sorted(model_counts.items())),
            "date_min": min(dates) if dates else None,
            "date_max": max(dates) if dates else None,
            "shared_output_paths": shared_paths,
        }

    polished_module_stats = {
        "status": "published",
        "latest_tag": tag,
        "content_date_min": min(all_dates) if all_dates else None,
        "content_date_max": max(all_dates) if all_dates else None,
        "flow_id": "asr-polish",
        "format": "markdown-h1",
        "total_db_records": sum(g["db_records"] for g in group_stats.values()),
        "total_md_files": sum(g["md_files"] for g in group_stats.values()),
        "total_completed_records": sum(
            g["completed_records"] for g in group_stats.values()
        ),
        "total_completed_with_failures_records": sum(
            g["completed_with_failures_records"] for g in group_stats.values()
        ),
        "total_input_chars": sum(g["input_chars"] for g in group_stats.values()),
        "total_output_chars": sum(g["output_chars"] for g in group_stats.values()),
        "total_raw_md_bytes": sum(g["raw_bytes"]["md"] for g in group_stats.values()),
        "total_audit_findings": sum(g["audit_findings"] for g in group_stats.values()),
        "total_revision_applied": sum(
            g["revision_applied"] for g in group_stats.values()
        ),
        "groups": group_stats,
        "delta_tags": [],
    }

    stats_path = repo_root / "catalog" / "stats.json"
    existing_stats: dict = {}
    if stats_path.is_file():
        try:
            existing_stats = json.loads(stats_path.read_text(encoding="utf-8"))
        except Exception:
            existing_stats = {}

    latest_tags = dict(existing_stats.get("latest_tags") or {})
    latest_tags["polished"] = tag
    delta_tags = dict(existing_stats.get("delta_tags") or {})
    delta_tags["polished"] = []
    modules = dict(existing_stats.get("modules") or {})
    modules["polished"] = polished_module_stats

    stats = {
        "latest_tags": latest_tags,
        "delta_tags": delta_tags,
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "creator": existing_stats.get("creator")
        or {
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

    state_rows, before_db_digest = query_polish_state(state_db, groups)
    if not state_rows:
        raise RuntimeError(f"No completed documents found in {state_db} for {groups}")
    asr_catalog = load_asr_catalog_map(repo_root, groups)

    def discover_raw_outputs() -> dict[str, Path]:
        mapping: dict[str, Path] = {}
        for row in state_rows:
            grp = row["source_group"]
            fname = row["file_name"]
            arc_key = f"data/polished_raw/{grp}/{fname}"
            src = (polish_root / str(row["output_path"])).resolve()
            if not src.is_file():
                raise FileNotFoundError(
                    f"Missing polished output file for doc id={row['id']}: {row['output_path']}"
                )
            mapping[arc_key] = src
        return mapping

    snapshot = create_snapshot({}, discover_raw_outputs, out_dir / "inputs", lock=lock)
    _, after_db_digest = query_polish_state(state_db, groups)
    if after_db_digest != before_db_digest:
        raise RuntimeError("Polish state.db changed during snapshot")

    rendered_root = out_dir / "rendered"
    if rendered_root.exists():
        shutil.rmtree(rendered_root)
    rendered_root.mkdir(parents=True, exist_ok=True)

    rendered_files: dict[str, Path] = {}
    group_entries: dict[str, list[tuple[Path, str]]] = {g: [] for g in groups}
    db_rows: list[dict] = []

    for row in state_rows:
        grp = row["source_group"]
        fname = row["file_name"]
        raw_key = f"data/polished_raw/{grp}/{fname}"
        raw_body = snapshot.files[raw_key].read_text(encoding="utf-8")

        asr_matches = asr_catalog.get((grp, fname))
        if asr_matches:
            # All shared entries for a single output file share the clean title stem
            heading_title = clean_heading_title(
                asr_matches[0].get("title"), row["title"]
            )
            entries_for_doc = asr_matches
        else:
            vid = (row.get("video_id") or "").strip()
            if not vid:
                raise RuntimeError(
                    f"Cannot resolve video_id for doc id={row['id']} ({grp}/{fname}): "
                    "not found in catalog/asr_*.csv and documents.video_id is NULL"
                )
            heading_title = clean_heading_title(None, row["title"])
            entries_for_doc = [
                {
                    "video_id": vid,
                    "upload_date": (row.get("publish_date") or "")[:10],
                    "title": heading_title,
                    "duration_sec": "",
                    "source_url": make_source_url(grp, vid),
                    "txt_rel_path": f"data/transcripts/{grp}/{fname}",
                }
            ]

        md_name = Path(fname).with_suffix(".md").name
        md_arc = f"data/polished/{grp}/{md_name}"
        if md_arc in rendered_files:
            raise ValueError(f"Duplicate rendered markdown path: {md_arc}")

        md_text = render_markdown_document(heading_title, raw_body)
        assert_public(md_text, f"markdown:{md_arc}")
        md_dest = rendered_root / md_arc
        md_dest.parent.mkdir(parents=True, exist_ok=True)
        md_dest.write_text(md_text, encoding="utf-8", newline="\n")

        out_bytes = md_dest.stat().st_size
        out_sha = sha256_file(md_dest)
        out_chars = len(md_text.strip())
        rendered_files[md_arc] = md_dest
        group_entries[grp].append((md_dest, md_arc))

        for entry in entries_for_doc:
            vid = str(entry["video_id"]).strip()
            upload_date = (
                str(entry.get("upload_date") or "").strip()
                or str(row.get("publish_date") or "")[:10]
            )
            row_title = clean_heading_title(entry.get("title"), heading_title)
            raw_dur = entry.get("duration_sec")
            dur_val = (
                float(raw_dur) if raw_dur not in (None, "") else None
            )
            src_url = (
                str(entry.get("source_url") or "").strip()
                or make_source_url(grp, vid)
            )
            src_txt_rel = (
                str(entry.get("txt_rel_path") or "").replace("\\", "/").strip()
                or f"data/transcripts/{grp}/{fname}"
            )
            db_rows.append(
                {
                    "source_group": grp,
                    "video_id": vid,
                    "upload_date": upload_date or None,
                    "title": row_title,
                    "source_url": src_url or None,
                    "duration_sec": dur_val,
                    "source_txt_path": src_txt_rel,
                    "polished_md_path": md_arc,
                    "flow_id": row.get("flow_id") or "asr-polish",
                    "status": row["status"],
                    "model_id": row.get("model_id") or None,
                    "input_chars": int(row["char_count"]),
                    "output_chars": out_chars,
                    "output_bytes": out_bytes,
                    "output_sha256": out_sha,
                    "total_chunks": int(row["total_chunks"]),
                    "completed_chunks": int(row["completed_chunks"]),
                    "audit_status": row.get("audit_status"),
                    "audit_findings": int(row["audit_findings"]),
                    "audit_high": int(row["audit_high"]),
                    "audit_medium": int(row["audit_medium"]),
                    "audit_low": int(row["audit_low"]),
                    "revision_status": row.get("revision_status"),
                    "revision_applied": int(row["revision_applied"]),
                    "revision_skipped": int(row["revision_skipped"]),
                    "revision_failed": int(row["revision_failed"]),
                    "updated_at": row.get("updated_at") or None,
                }
            )

    db_rows.sort(
        key=lambda r: (
            r["source_group"],
            r.get("upload_date") or "",
            r["polished_md_path"],
            r["video_id"],
        )
    )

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

    source_snapshot_meta = {
        "policy_version": POLICY_VERSION,
        "consistency": snapshot.metadata["consistency"],
        "databases": {"polished_state": {"logical_sha256": before_db_digest}},
        "rendered_files_count": len(rendered_files),
        "exported_db_rows": db_report["exported_rows"],
    }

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
    if metadata_root.exists():
        shutil.rmtree(metadata_root)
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
    from package_delta import write_item_index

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
            help="Staging directory (default: release_dist/<tag>)",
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
    out_dir = args.out_dir or (DEFAULT_DIST_ROOT / tag)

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
