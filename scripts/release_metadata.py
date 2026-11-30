"""Staged baseline promotion and derived public release metadata."""
from __future__ import annotations

import csv
from collections import Counter
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from archive_common import update_release_index
from entity_index import load_item_index, write_item_index
from export_constants import ALLOWED_GROUPS, IMAGE_EXTENSIONS
from export_policy import verify_text_file_sanitized

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "chosenecho/weimingzi_archive"
README_TABLE_START = "<!-- AUTO_SNAPSHOT_TABLE_START -->"
README_TABLE_END = "<!-- AUTO_SNAPSHOT_TABLE_END -->"

def format_size(num_bytes: int) -> str:
    units = ("B", "KiB", "MiB", "GiB")
    val = float(num_bytes)
    for u in units:
        if val < 1024.0 or u == units[-1]:
            return f"{val:.2f} {u}" if u != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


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
    polished_pkg: dict | None = None,
) -> None:
    stats_path = repo_root / "catalog" / "stats.json"
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    delta_tags = dict(stats.get("delta_tags") or {"asr": [], "archive": []})

    for stream, package in (("asr", asr_pkg), ("archive", arc_pkg), ("polished", polished_pkg)):
        if package is None:
            continue
        if package["tag"] in delta_tags.get(stream, []):
            # A recovered publication can replay this callback. Never count twice.
            if stream == "asr":
                asr_pkg = None
            elif stream == "archive":
                arc_pkg = None
            else:
                polished_pkg = None
            continue
        index_path = repo_root / "catalog" / f"items_{stream}.jsonl"
        records = load_item_index(index_path)
        for record in package["change_records"]:
            records[record["entity_key"]] = {k: v for k,v in record.items() if k != "operation"}
        write_item_index(index_path, records)
        update_release_index(repo_root, package["manifest"], package["out_dir"] / "MANIFEST.json")
    if asr_pkg is None and arc_pkg is None and polished_pkg is None:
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

    if polished_pkg is not None:
        _update_polished_metadata(repo_root, stats, delta_tags, polished_pkg)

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


# Counts retain their own units: database rows and shared output files differ.
_SUMMARY_METRICS = {
    "asr": (("total_db_records", "条记录"), ("total_duration_hours", "h"),
            ("total_txt_files", "份 `.txt`"), ("total_srt_files", "份 `.srt`"),
            ("total_json_files", "份词级 `.json`")),
    "archive": (("total_videos", "条视频"), ("total_dynamics", "条动态"),
                ("total_articles", "篇专栏"), ("total_comments", "条精选评论"),
                ("total_platform_srt_files", "份平台 `.srt`"), ("total_images", "张图片/封面")),
    "polished": (("total_db_records", "条记录"), ("total_md_files", "份 Markdown"),
                 ("total_output_chars", "字")),
}
_STREAM_LABELS = {"asr": "ASR 转录", "archive": "多平台归档", "polished": "润色精校"}
_CATALOG_LINKS = {
    "asr": (("asr_bili", "asr_bili_23191782"), ("asr_yt", "asr_yt_wujixuanshi")),
    "archive": (("videos_bili", "videos_bili_23191782"), ("videos_yt", "videos_yt_wujixuanshi"),
                ("dynamics", "dynamics_bili_23191782"), ("articles", "articles_bili_23191782")),
    "polished": (("polished_bili", "polished_bili_23191782"), ("polished_yt", "polished_yt_wujixuanshi")),
}


def _statistics_summary(stream: str, module: dict) -> str:
    parts = []
    for key, unit in _SUMMARY_METRICS.get(stream, ()):
        value = module.get(key)
        if value is not None:
            number = f"{value:,.2f}" if key == "total_duration_hours" else f"{value:,}"
            parts.append(f"{number}{unit}" if unit == "h" else f"{number} {unit}")
    return "、".join(parts) if parts else "细项统计未记录"


def _statistics_range(module: dict) -> str:
    dates_min, dates_max = [], []
    def collect(section):
        if not isinstance(section, dict):
            return
        if section.get("date_min"):
            dates_min.append(section["date_min"])
        if section.get("date_max"):
            dates_max.append(section["date_max"])
        for value in section.values():
            if isinstance(value, dict):
                collect(value)
    collect(module.get("groups", {}))
    start = module.get("content_date_min") or min(dates_min, default="未记录")
    end = module.get("content_date_max") or max(dates_max, default="未记录")
    return f"{start} ~ {end}"


def _release_summary(repo_root: Path, stream: str, tag: str, baseline: bool) -> dict:
    """Resolve package evidence before rendering; never substitute union stats."""
    path = repo_root / "manifests" / tag / "MANIFEST.json"
    manifest = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    dates = manifest.get("date_range") or {}
    span = f"{dates.get('start') or '未记录'} ~ {dates.get('end') or '未记录'}"
    facts = []
    if manifest.get("total_archive_bytes") is not None:
        facts.append("压缩 " + format_size(manifest["total_archive_bytes"]))
    if "assets" in manifest:
        assets = manifest["assets"]
        facts.append(f"{len(assets):,} 个分包")
        if all(isinstance(asset.get("files"), int) for asset in assets):
            facts.append(f"{sum(asset['files'] for asset in assets):,} 个文件")
    if baseline:
        path = repo_root / "catalog" / "baselines" / f"{tag}.json"
        snapshot = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        module = snapshot.get("statistics", {}) if snapshot.get("tag") == tag and snapshot.get("stream") == stream else {}
        if not dates:
            span = _statistics_range(module)
        facts.insert(0, _statistics_summary(stream, module))
    else:
        facts.insert(0, "时间段新增或更新的发布内容与增量索引库")
    return {"tag": tag, "span": span, "content": "；".join(facts),
            "repo": manifest.get("repo") or DEFAULT_REPO}


def _render_snapshot_section(streams: list[dict]) -> str:
    """Render resolved baseline, delta and cumulative summaries only."""
    lines = [README_TABLE_START,
             "| 发布流 | 类型与版本 | 时间跨度 | 覆盖内容 | 在线目录与账本 |",
             "| --- | --- | --- | --- | --- |"]
    totals = []
    for entry in streams:
        stream, label = entry["stream"], entry["label"]
        for kind, release in [("基线", entry["baseline"])] + [("增量", delta) for delta in entry["deltas"]]:
            tag = release["tag"]
            links = [f"[`{name}`](catalog/{stem}.csv)" for name, stem in _CATALOG_LINKS.get(stream, ())] if kind == "基线" else []
            links.append(f"[`MANIFEST`](manifests/{tag}/MANIFEST.json)")
            lines.append(f"| **{label}** (`{stream}`) | {kind} [`{tag}`](https://github.com/{release['repo']}/releases/tag/{tag}) | {release['span']} | {release['content']} | " + " · ".join(links) + " |")
        totals.append(f"{label}共 **{entry['total']}**（`{entry['span']}`）")
    lines.extend(["", "> 累计覆盖（基线 + 增量）：" + "；".join(totals) + "。完整统计见 [`catalog/stats.json`](catalog/stats.json)。", README_TABLE_END])
    return "\n".join(lines)


def update_readme_snapshot_section(repo_root: Path, stats: dict) -> None:
    """Replace only marker bytes, preserving all surrounding bytes and newlines."""
    path = repo_root / "README.md"
    if not path.is_file():
        return
    content = path.read_bytes()
    start_marker, end_marker = README_TABLE_START.encode(), README_TABLE_END.encode()
    if start_marker not in content or end_marker not in content:
        return
    start = content.index(start_marker)
    end = content.index(end_marker, start) + len(end_marker)
    streams = []
    for stream, module in stats.get("modules", {}).items():
        if not isinstance(module, dict) or not module.get("latest_tag"):
            continue
        streams.append({"stream": stream, "label": _STREAM_LABELS.get(stream, stream),
                        "baseline": _release_summary(repo_root, stream, module["latest_tag"], True),
                        "deltas": [_release_summary(repo_root, stream, tag, False) for tag in module.get("delta_tags", [])],
                        "total": _statistics_summary(stream, module), "span": _statistics_range(module)})
    updated = _render_snapshot_section(streams).encode("utf-8")
    path.write_bytes(content[:start] + updated + content[end:])


def promote_baseline_metadata(out_dir: Path, shadow_repo_root: Path, stream: str, manifest: dict) -> None:
    """Promote only this stream's staged state, merging the current other stream."""
    import shutil
    from archive_common import atomic_write_json, update_release_index
    def reject_link(path: Path) -> None:
        # Junctions, like symlinks, can turn outside bytes into regular shadow files.
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("Baseline metadata must not contain symbolic links or junctions")

    reject_link(out_dir)
    context_path = out_dir / "PACKAGE_CONTEXT.json"
    reject_link(context_path)
    reject_link(out_dir / "MANIFEST.json")
    if not context_path.is_file():
        raise ValueError("Missing baseline package context; repackage before publishing")
    context = json.loads(context_path.read_text(encoding="utf-8"))
    index_path = shadow_repo_root / "catalog" / "releases.json"
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {"streams": {}}
    if index.get("streams", {}).get(stream) != context.get("expected_stream"):
        raise ValueError("This release stream changed after packaging; prepare a new baseline")
    staged = out_dir / "metadata"
    reject_link(staged)
    if not staged.is_dir():
        raise FileNotFoundError("Missing staged metadata; repackage before publishing")
    # Inspect the whole tree before copying any file or reading staged statistics.
    # Walk explicitly so directory links are rejected before descending into them.
    pending, sources = [staged], []
    while pending:
        for source in sorted(pending.pop().iterdir()):
            reject_link(source)
            if source.is_dir():
                pending.append(source)
            elif source.is_file():
                sources.append(source)
    for source in sources:
        relative = source.relative_to(staged)
        if (source.is_file()
                and relative.as_posix() not in {"catalog/releases.json", "catalog/stats.json"}
                and relative.parts[:2] != ("catalog", "baselines")):
            target = shadow_repo_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    stats_path = shadow_repo_root / "catalog" / "stats.json"
    current = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.is_file() else {}
    prepared_path = staged / "catalog" / "stats.json"
    if prepared_path.is_file():
        prepared = json.loads(prepared_path.read_text(encoding="utf-8"))
        current.setdefault("modules", {})[stream] = prepared["modules"][stream]
        current["modules"][stream]["delta_tags"] = []
        current["modules"][stream]["latest_tag"] = manifest["tag"]
        # Capture the packaged baseline, before later deltas change union statistics.
        baseline = {"schema_version": 1, "tag": manifest["tag"], "stream": stream,
                    "statistics": current["modules"][stream]}
        from export_policy import assert_public
        assert_public(baseline, "baseline statistics")
        baseline_path = shadow_repo_root / "catalog" / "baselines" / f"{manifest['tag']}.json"
        atomic_write_json(baseline_path, baseline)
        current.setdefault("latest_tags", {})[stream] = manifest["tag"]
        current.setdefault("delta_tags", {})[stream] = []
        current["updated_at_utc"] = prepared["updated_at_utc"]
        current.setdefault("creator", prepared.get("creator", {}))
        from export_policy import assert_public
        assert_public(current, "promoted stats")
        atomic_write_json(stats_path, current)
    update_release_index(shadow_repo_root, manifest, out_dir / "MANIFEST.json")
    update_readme_snapshot_section(shadow_repo_root, current)


def capture_baseline_context(out_dir: Path, repo_root: Path, stream: str) -> None:
    from archive_common import atomic_write_json
    from publish_state import assert_staging_available
    assert_staging_available(repo_root, out_dir)
    path = repo_root / "catalog" / "releases.json"
    index = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"streams": {}}
    atomic_write_json(out_dir / "PACKAGE_CONTEXT.json", {"stream": stream, "expected_stream": index.get("streams", {}).get(stream)})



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



def _update_polished_metadata(repo_root: Path, stats: dict, delta_tags: dict, package: dict) -> None:
    """Derive the full published union, preserving the base and other streams."""
    records = load_item_index(repo_root / "catalog" / "items_polished.jsonl")
    by_key = {}
    for group in ALLOWED_GROUPS:
        path = repo_root / "catalog" / f"polished_{group}.csv"
        if path.is_file():
            with path.open(encoding="utf-8", newline="") as handle:
                for old in csv.DictReader(handle):
                    row = dict(old, source_group=group,
                               polished_md_path=old.get("polished_md_rel_path", ""),
                               source_txt_path=old.get("source_txt_rel_path", ""))
                    record = records.get(f"{group}:polished:{row['video_id']}", {})
                    row["output_bytes"] = record.get("file_sizes", {}).get(row["polished_md_path"], 0)
                    by_key[(group, row["video_id"])] = row
    for record in records.values():
        if record.get("polished_row"):
            row = record["polished_row"]
            by_key[(row["source_group"], row["video_id"])] = row
    rows = list(by_key.values())
    groups = sorted({row["source_group"] for row in rows} | set(stats.get("modules", {}).get("polished", {}).get("groups", {})))
    base_tag = stats.get("modules", {}).get("polished", {}).get("latest_tag") or package["manifest"]["base_tag"]
    catalogs, derived = build_stats_and_catalogs(rows, {}, groups, base_tag, repo_root)
    tags = delta_tags.setdefault("polished", [])
    if package["tag"] not in tags:
        tags.append(package["tag"])
    module = derived["modules"]["polished"]
    module["delta_tags"] = list(tags)
    stats.setdefault("modules", {})["polished"] = module
    stats.setdefault("latest_tags", {})["polished"] = base_tag
    for group, entries in catalogs.items():
        path = repo_root / "catalog" / f"polished_{group}.csv"
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDNAMES)
            writer.writeheader()
            writer.writerows(entries)
        verify_text_file_sanitized(path)
    destination = repo_root / "manifests" / package["tag"]
    destination.mkdir(parents=True, exist_ok=True)
    for filename in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl"):
        shutil.copy2(package["out_dir"] / filename, destination / filename)
        verify_text_file_sanitized(destination / filename)

# Explicit stream name for callers that handle several streams.
build_polished_stats_and_catalogs = build_stats_and_catalogs


def recover_before_package(repo_root: Path, repo: str, tag: str, keep_dist: bool = False) -> bool:
    """Resume transactions before touching input staging; report same-tag recovery."""
    from publish_state import recover_pending
    same_tag = False
    for path in (repo_root / ".state" / "publish").glob("*.json"):
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("repo") != repo or state.get("phase") == "complete":
            continue
        matching = tag == "auto" or any(p.get("tag") == tag for p in state.get("packages", []))
        if matching and state.get("draft_only"):
            raise RuntimeError("A verified draft is pending; use the resume command to finish it")
        same_tag = same_tag or matching
    recover_pending(repo_root, repo, keep_dist=keep_dist)
    return same_tag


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
