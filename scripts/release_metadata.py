"""Staged baseline promotion and derived public release metadata."""
from __future__ import annotations

import csv
import hashlib
from collections import Counter
import json
from datetime import datetime, timezone
from pathlib import Path

from archive_common import (ALLOWED_GROUPS, IMAGE_EXTENSIONS, atomic_write_json, format_size, make_source_url,
                            load_release_index, sha256_file, jsonl_records, updated_release_index, validate_manifest)
from archive_schema import CATALOG_FIELDS, PARENTS
from entity_index import load_item_index, write_item_index
from export_policy import assert_public, verify_text_file_sanitized

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "chosenecho/weimingzi_archive"
README_TABLE_START = "<!-- AUTO_SNAPSHOT_TABLE_START -->"
README_TABLE_END = "<!-- AUTO_SNAPSHOT_TABLE_END -->"


def write_changes(out_dir, records):
    """Hash LF bytes as stored by Git under manifests/*/*."""
    path = out_dir / "CHANGES.jsonl"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return dict(name=path.name, sha256=sha256_file(path))


def write_controls(out_dir, manifest):
    assert_public(manifest, "manifest")
    validate_manifest(manifest)
    path = out_dir / "MANIFEST.json"
    atomic_write_json(path, manifest)
    entries = [*manifest["assets"], manifest["changes"], dict(name=path.name, sha256=sha256_file(path))]
    sums = "".join(f"{entry['sha256']}  {entry['name']}\n" for entry in entries)
    (out_dir / "SHA256SUMS.txt").write_bytes(sums.encode("utf-8"))
    return path


def delta_items(delta):
    for key in ("items", *PARENTS, "comments", "supplemental"):
        yield from delta.get(key, ())


def detected_delta(repo_root, stream, dates, **payload):
    groups = sorted({item["group"] for item in delta_items(payload)})
    if not groups:
        return None
    # A comment-only update can have no parent publication date.
    if not dates:
        dates = [datetime.now(timezone.utc).date().isoformat()]
    return dict(payload, groups=groups, date_start=min(dates), date_end=max(dates),
                dependency=release_dependency(repo_root, stream))


def write_delta_manifest(stream, tag, repo, delta, assets, out_dir):
    polished = stream == "polished"
    records = [dict(item["entity_record"], operation=item.get("operation", "add"), last_release_tag=tag)
               for item in delta_items(delta)]
    records.sort(key=lambda row: row["entity_key"])
    assert_public(records, "changes")
    change_info = write_changes(out_dir, records)
    dep = delta["dependency"]
    # Preserve field order for existing publication tools.
    manifest = dict(schema_version=2)
    if polished:
        manifest.update(db_schema_version=2, release_type="delta", **dep)
    else:
        manifest.update(release_type="delta", base_tag=dep["base_tag"])
    manifest.update(date_range=dict(start=delta["date_start"], end=delta["date_end"]), tag=tag, repo=repo,
                    created_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    modules=[stream], groups=delta["groups"])
    if polished:
        manifest["assets"] = assets
    manifest.update(total_archive_bytes=sum(a["archive_bytes"] for a in assets),
                    total_raw_bytes=sum(a["raw_bytes"] for a in assets))
    if polished:
        manifest.update(source_snapshot=delta["source_snapshot"], changes=change_info)
    else:
        manifest.update(assets=assets, db_schema_version=3 if delta.get("supplemental") else 1, changes=change_info, parent_tag=dep["parent_tag"],
                        sequence=dep["sequence"], source_snapshot=delta.get("source_snapshot", {"export_policy_version": 1}))
    write_controls(out_dir, manifest)
    return manifest, records


def write_csv(path, fields, rows, newline="\r\n"):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator=newline)
        writer.writeheader()
        writer.writerows(rows)
    verify_text_file_sanitized(path)


def merge_csv(csv_path, new_rows, key_col, sort_key, reverse=False, newest_first=None,
              *, create=False, comments=None):
    if csv_path.is_file():
        with csv_path.open(encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            fields, rows = list(reader.fieldnames or []), list(reader)
    elif create and new_rows:
        fields, rows = list(new_rows[0]), []
    else:
        raise FileNotFoundError(f"Expected existing catalog CSV: {csv_path}")
    if new_rows:
        by_key = {row[key_col]: row for row in rows}
        for row in new_rows:
            by_key[row[key_col]] = {k: row.get(k, "") for k in fields}
        rows = sorted(by_key.values(), key=sort_key, reverse=reverse)
        if newest_first:
            rows.sort(key=lambda row: row.get(newest_first) or "", reverse=True)
    if comments and "archived_comments" in fields:
        for row in rows:
            comments(row)
    elif not new_rows:
        return rows
    write_csv(csv_path, fields, rows)
    return rows


ASR_EXTENSIONS = ("txt", "srt", "json")


def asr_catalog_row(group, video_id, date, title, seconds, paths, status, finished):
    entry = dict(video_id=video_id, upload_date=date, title=title,
                 duration_sec=round(float(seconds), 2) if seconds is not None else "",
                 source_url=make_source_url(group, video_id))
    for ext in ASR_EXTENSIONS:
        entry[ext + "_rel_path"] = paths[ext + "_path"] or ""
    entry.update(asr_status=status, asr_finished_at=finished or "")
    return entry


def asr_group_stats(rows, *, duration=None, files=None, raw_bytes=None):
    """Baseline counts files on disk and uses unrounded durations. Deltas use the merged CSV."""
    baseline = files is not None
    paths = Counter(r["txt_rel_path"] for r in rows if r.get("txt_rel_path"))
    if files is None:
        files = {"txt": len(paths)}
        for ext in ("srt", "json"):
            key = ext + "_rel_path"
            files[ext] = len({r[key] for r in rows if r.get(key)})
    if duration is None:
        duration = sum(float(r["duration_sec"]) for r in rows if r.get("duration_sec"))
    dates = [r["upload_date"] for r in rows if r.get("upload_date")]
    result = dict(db_records=len(rows), asr_done_records=sum(r.get("asr_status") == "done" for r in rows),
                  duration_hours=round(duration / 3600, 2))
    if baseline or dates:
        result.update(date_min=min(dates, default=None), date_max=max(dates, default=None))
    result["files"] = files
    if baseline:
        result["raw_bytes"] = raw_bytes
    result["shared_output_paths"] = sorted(p for p, n in paths.items() if n > 1)
    return result


def asr_totals(groups):
    result = dict(total_db_records=sum(g["db_records"] for g in groups))
    for ext in ASR_EXTENSIONS:
        result[f"total_{ext}_files"] = sum(g["files"][ext] for g in groups)
    result["total_duration_hours"] = round(sum(g["duration_hours"] for g in groups), 2)
    return result


def archive_counts(groups):
    return {"total_" + section: sum(g.get(section, {}).get("count", 0) for g in groups)
            for section in PARENTS}


def archive_file_totals(groups):
    return dict(
        total_comments=sum(g.get(section, {}).get("comments", {}).get("comments", 0)
                           for g in groups for section in PARENTS),
        total_images=sum(g.get("images_files", 0) for g in groups),
        total_platform_srt_files=sum(g.get("videos", {}).get("platform_srt_files", 0) for g in groups),
    )


def _check_paths(*paths):
    if any(p.resolve() != p or p.is_symlink() for p in paths):
        raise ValueError("Linked release metadata path")


def _promotion_controls(root, out, manifest, index=None):
    """Stage the exact bytes checked against the release chain for either promotion."""
    dest = root / "manifests" / manifest["tag"]
    changes = manifest.get("changes")
    files = {}
    names = ["MANIFEST.json", "SHA256SUMS.txt"] + (["CHANGES.jsonl"] if changes else [])
    for name in names:
        _check_paths(out / name, dest / name)
        files[dest / name] = raw = (out / name).read_bytes()
        verify_text_file_sanitized(out / name, raw)
    if changes and (changes["name"] != "CHANGES.jsonl"
                    or hashlib.sha256(files[dest / "CHANGES.jsonl"]).hexdigest() != changes["sha256"].lower()):
        raise ValueError("Staged change records differ from manifest")
    index = updated_release_index(root, manifest, out / "MANIFEST.json", index=index, payload=files[dest / "MANIFEST.json"])
    return index, files


def _write_metadata(files):
    for target, data in files.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def update_repo_metadata(repo_root, asr_pkg, arc_pkg, polished_pkg=None):
    """Check the whole batch against one chain and promote the same control bytes."""
    repo_root = repo_root.resolve()
    catalog = repo_root / "catalog"
    stats_path = catalog / "stats.json"
    stats = json.loads(stats_path.read_bytes())
    delta_tags = dict(stats.get("delta_tags") or {"asr": [], "archive": []})
    index, controls, indexes = None, {}, {}
    for stream, package in (("asr", asr_pkg), ("archive", arc_pkg), ("polished", polished_pkg)):
        if package is None:
            continue
        out, tag, manifest = package["out_dir"].resolve(), package["tag"], package["manifest"]
        if (manifest["tag"] != tag or manifest.get("modules") != [stream]
                or manifest.get("release_type") != "delta"):
            raise ValueError("Delta package does not match staged manifest")
        index, files = _promotion_controls(repo_root, out, manifest, index)
        if tag in delta_tags.get(stream, []):
            continue
        changes = files[repo_root / "manifests" / tag / "CHANGES.jsonl"]
        if list(jsonl_records(changes)) != package["change_records"]:
            raise ValueError("Delta change records differ from staged manifest")
        records = load_item_index(catalog / f"items_{stream}.jsonl")
        for record in package["change_records"]:
            group, key = record["group"], record["entity_key"]
            if group not in manifest["groups"] or not key.startswith(group + ":"):
                raise ValueError("Unexpected creator in delta change records")
            if record.get("operation") == "remove":
                records.pop(key, None)
            else:
                records[key] = {k: v for k, v in record.items() if k != "operation"}
        indexes[stream] = {key: records[key] for key in sorted(records)}
        controls.update(files)
        delta_tags.setdefault(stream, []).append(tag)
    if not controls:
        return

    if "asr" in indexes:
        asr_mod = stats["modules"]["asr"]
        for grp, new_rows in asr_pkg["csv_rows_by_group"].items():
            csv_path = catalog / f"asr_{grp}.csv"
            merged = merge_csv(csv_path, new_rows, "video_id", sort_key=lambda r: (
                r.get("upload_date") or "", r.get("txt_rel_path") or "", r.get("video_id") or ""))
            asr_mod["groups"][grp].update(asr_group_stats(merged))

        groups = asr_mod["groups"].values()
        asr_mod.update(asr_totals(groups))
        if dates := [g["date_max"] for g in groups if g.get("date_max")]:
            asr_mod["content_date_max"] = max(dates)

    if "polished" in indexes:
        _update_polished_metadata(catalog, stats, polished_pkg, indexes["polished"])

    if "archive" in indexes:
        module = stats["modules"]["archive"]
        module["content_date_max"] = max(module.get("content_date_max") or "", arc_pkg["date_end"])
    recompute_index_stats(repo_root, stats, indexes, arc_pkg)
    _write_metadata(controls)
    for stream, records in indexes.items():
        stats["modules"][stream]["delta_tags"] = delta_tags[stream]
        write_item_index(catalog / f"items_{stream}.jsonl", records)
    atomic_write_json(catalog / "releases.json", index)
    stats["delta_tags"] = delta_tags
    stats["updated_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats_path.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    verify_text_file_sanitized(stats_path)
    update_readme_snapshot_section(repo_root, stats)


def recompute_index_stats(repo_root, stats, indexes=None, archive=None):
    """An explicit batch never recomputes unrelated streams from incomplete indexes."""
    catalog = repo_root / "catalog"
    for stream in ("asr", "archive"):
        records = (load_item_index(catalog / f"items_{stream}.jsonl") if indexes is None else indexes.get(stream))
        if not records:
            continue
        mod = stats["modules"][stream]
        if stream == "archive":
            update_archive_catalogs(catalog, mod, records, archive)
        for group, gstat in mod["groups"].items():
            selected = [r for r in records.values() if r["group"] == group]
            if not selected:
                continue
            files = {p: n for record in selected for p, n in record.get("file_sizes", {}).items()}
            if stream == "asr":
                gstat["raw_bytes"] = {ext: sum(n for p, n in files.items() if p.endswith("." + ext))
                                      for ext in ASR_EXTENSIONS}
                continue
            gstat["total_files"] = len(files)
            gstat["images_files"] = sum(Path(path).suffix.lower() in IMAGE_EXTENSIONS for path in files)
            videos = gstat["videos"]
            videos["info_json_files"] = sum(path.endswith(".info.json") for path in files)
            videos["platform_srt_files"] = sum(path.endswith(".srt") for path in files)
            for section, (kind, _, _) in PARENTS.items():
                summaries = [r.get("comment_stats", {}) for r in selected
                             if r.get("entity_type") == "comments" and r.get("carrier_kind") == kind]
                if summaries:
                    totals = gstat.setdefault(section, {}).setdefault("comments", {})
                    for key in ("comments", "carriers", "pinned", "up_comments"):
                        totals[key] = sum(entry.get(key, 0) for entry in summaries)
                    totals["date_max"] = max(entry.get("date_max", "") for entry in summaries)
        if stream == "archive":
            mod.update(archive_file_totals(mod["groups"].values()))


def update_archive_catalogs(catalog, module, records, package):
    for section, (kind, key, _) in PARENTS.items():
        video = kind == "video"
        updates = package[CATALOG_FIELDS[section]] if package else {}
        for group in ALLOWED_GROUPS:
            path = catalog / f"{section}_{group}.csv"
            changes = updates.get(group)
            if not changes and not path.is_file():
                continue

            def refresh(row):
                parent = records.get(f"{group}:{kind}:{row[key]}", {})
                oid = parent.get("comment_oid") or (row.get("aid") if video else row[key]) or ""
                carrier = records.get(f"{group}:comments:{kind}:{oid}")
                if carrier:
                    row["archived_comments"] = carrier.get("comment_stats", {}).get("comments", 0)

            summary = module["groups"].get(group, {}).get(section, {})
            first_posts = not video and not summary.get("count")
            rows = merge_csv(path, changes, key,
                             lambda r: ("" if video else r.get("published_at") or "", r.get(key) or ""),
                             reverse=not video, newest_first="upload_date" if video else None,
                             create=first_posts, comments=refresh)
            if not changes:
                continue
            module["groups"][group][section] = summary
            summary["count"] = len(rows)
            if video:
                dates = [r["upload_date"] for r in rows if len(r.get("upload_date") or "") == 10]
                summary["platform_srt_files"] = sum(str(r.get("has_platform_srt")) == "1" for r in rows)
            else:
                dates = [r["published_at"][:10] for r in rows if len(r.get("published_at") or "") >= 10]
            if first_posts:
                summary["date_min"] = min(dates, default=None)
                summary.setdefault("comments", {"comments": 0, "carriers": 0})
            if dates:
                summary["date_max"] = max(dates)
    if package:
        module.update(archive_counts(module["groups"].values()))


# Counts retain their own units: database rows and shared output files differ.
_SUMMARY_METRICS = {
    "asr": (("total_db_records", "条记录"), ("total_duration_hours", "h"),
            ("total_txt_files", "份 `.txt`"), ("total_srt_files", "份 `.srt`"),
            ("total_json_files", "份词级 `.json`")),
    "archive": (("total_videos", "条视频"), ("total_dynamics", "条动态"),
                ("total_articles", "篇专栏"), ("total_comments", "条精选评论"),
                ("total_platform_srt_files", "份平台 `.srt`"), ("total_images", "张图片/封面")),
    "polished": (("total_videos", "条视频"), ("total_parts", "个分P"),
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


def baseline_context(root, stream):
    path = root / "catalog/releases.json"
    return {stream: load_release_index(path)["streams"].get(stream) if path.exists() else None}


def promote_baseline_metadata(out_dir: Path, repo_root: Path, stream: str, manifest: dict, *, check_only=False) -> None:
    """Promote this stream's staged metadata into repo_root while preserving other streams."""
    out_dir, repo_root = out_dir.resolve(), repo_root.resolve()
    tag = manifest["tag"]
    index, files = _promotion_controls(repo_root, out_dir, manifest)
    if (manifest.get("modules", [tag.split("-")[0]]) != [stream]
            or manifest.get("release_type", "base") != "base"):
        raise ValueError("Baseline manifest does not match publication")
    if index["streams"][stream]["deltas"]:
        raise ValueError("Cannot replace a live delta chain with its original baseline")

    # Older staging directories have no context. Retrying an identical promotion is safe.
    context = out_dir / "baseline-context.json"
    _check_paths(context)
    if context.exists():
        live = baseline_context(repo_root, stream)
        if live != json.loads(context.read_bytes()) and live[stream] != index["streams"][stream]:
            raise ValueError("Baseline stream changed since staging")

    catalog = out_dir / "metadata/catalog"
    groups = manifest.get("groups", ALLOWED_GROUPS)
    kinds = PARENTS if stream == "archive" else (stream,)
    items = catalog / f"items_{stream}.jsonl"
    sources = [items] + [p for group in groups for kind in kinds
                         if (p := catalog / f"{kind}_{group}.csv").is_file()]
    prepared_path = catalog / "stats.json"
    baseline_path = repo_root / "catalog/baselines" / f"{tag}.json"
    index_path = repo_root / "catalog/releases.json"
    stats_path = repo_root / "catalog" / "stats.json"
    _check_paths(prepared_path, baseline_path, index_path, stats_path, repo_root / "README.md")
    for source in sources:
        target = repo_root / "catalog" / source.name
        _check_paths(source, target)
        files[target] = raw = source.read_bytes()
        assert_public(raw.decode("utf-8"), source.name)
    records = load_item_index(items, raw=files[repo_root / "catalog" / items.name])
    if any(r["group"] not in groups or not k.startswith(r["group"] + ":") for k, r in records.items()):
        raise ValueError("Item outside baseline groups")
    current = json.loads(stats_path.read_bytes()) if stats_path.is_file() else {}
    baseline = None
    if prepared_path.is_file():
        prepared = json.loads(prepared_path.read_text(encoding="utf-8"))
        module = prepared["modules"][stream]
        if module["latest_tag"] != tag or not set(module.get("groups", {})).issubset(groups):
            raise ValueError("Stale baseline statistics")
        module["delta_tags"] = []
        current.setdefault("modules", {})[stream] = module
        baseline = dict(schema_version=1, tag=tag, stream=stream, statistics=module)
        current.setdefault("latest_tags", {})[stream] = tag
        current.setdefault("delta_tags", {})[stream] = []
        current["updated_at_utc"] = prepared["updated_at_utc"]
        current.setdefault("creator", prepared.get("creator", {}))
        assert_public(current, "promoted stats")
    if check_only:
        return
    _write_metadata(files)
    if baseline:
        atomic_write_json(baseline_path, baseline)
        atomic_write_json(stats_path, current)
    atomic_write_json(index_path, index)
    update_readme_snapshot_section(repo_root, current)



CSV_FIELDNAMES = ("video_id upload_date title duration_sec part_count source_url polished_md_rel_path "
                  "status model_id input_chars output_chars updated_at").split()


def baseline_stats(root, stream, tag, module):
    try:
        previous = json.loads((root / "catalog/stats.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    latest = dict(previous.get("latest_tags") or {})
    if stream == "archive" and "asr" not in latest and previous.get("latest_tag"):
        latest["asr"] = previous["latest_tag"]
    latest[stream] = tag
    modules = dict(previous.get("modules") or {})
    modules[stream] = module
    if stream == "asr":
        modules.setdefault("archive", dict(status="planned", upstream_tool="https://github.com/chosenecho/biliyt-archiver"))
    creator = dict(name="未明子 / wujixuanshi",
                   bilibili=dict(uid="23191782", url="https://space.bilibili.com/23191782"),
                   youtube=dict(handle="@wujixuanshi", url="https://www.youtube.com/@wujixuanshi"))
    stats = dict(latest_tags=latest)
    if stream == "polished":
        stats["delta_tags"] = dict(previous.get("delta_tags") or {}, polished=[])
        creator = previous.get("creator") or creator
    stats.update(updated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 creator=creator, modules=modules)
    return stats


def polished_groups(db_rows, groups):
    grouped = {group: [] for group in groups}
    for row in db_rows:
        if row["source_group"] in grouped:
            grouped[row["source_group"]].append(row)
    for group, rows in grouped.items():
        rows.sort(key=lambda r: (r.get("upload_date") or "", r.get("polished_md_path") or "", r.get("video_id") or ""))
        yield group, rows


def polished_catalog(rows):
    result = []
    for r in rows:
        duration = r.get("duration_sec")
        result.append(dict(
            video_id=r["video_id"], upload_date=r.get("upload_date") or "", title=r["title"],
            duration_sec=round(float(duration), 2) if duration not in (None, "") else "",
            part_count=int(r.get("part_count") or 1), source_url=r.get("source_url") or "",
            polished_md_rel_path=r["polished_md_path"], status=r["status"], model_id=r.get("model_id") or "",
            input_chars=int(r["input_chars"]), output_chars=int(r["output_chars"]), updated_at=r.get("updated_at") or "",
        ))
    return result


def build_stats_and_catalogs(
    db_rows: list[dict],
    rendered_files: dict[str, Path],
    groups: list[str],
    tag: str,
    repo_root: Path = REPO_ROOT,
) -> tuple[dict[str, list[dict]], dict]:
    catalogs, module = _polished_module(db_rows, groups, tag)
    return catalogs, baseline_stats(repo_root, "polished", tag, module)


def _polished_module(db_rows, groups, tag):
    catalogs, group_stats, all_dates = {}, {}, []
    for group, source in polished_groups(db_rows, groups):
        rows = catalogs[group] = polished_catalog(source)
        # Shared Markdown counts once, using the first record in catalog order.
        by_path = {}
        for r in source:
            by_path.setdefault(r["polished_md_path"], r)
        dates = [r["upload_date"] for r in rows if r["upload_date"]]
        all_dates.extend(dates)
        models = Counter(r["model_id"] for r in rows if r["model_id"])
        completed = sum(r["status"] == "completed" for r in rows)
        group_stats[group] = dict(
            videos=len(rows), parts=sum(r["part_count"] for r in rows),
            multi_part_videos=sum(r["part_count"] > 1 for r in rows), db_records=len(rows),
            md_files=len(by_path), completed_records=completed, failed_records=len(rows) - completed,
            input_chars=sum(int(r["input_chars"]) for r in by_path.values()),
            output_chars=sum(int(r["output_chars"]) for r in by_path.values()),
            raw_bytes={"md": sum(int(r["output_bytes"]) for r in by_path.values())},
            models=dict(sorted(models.items())), date_min=min(dates, default=None), date_max=max(dates, default=None),
        )

    polished_module_stats = {
        "status": "published",
        "latest_tag": tag,
        "db_schema_version": 2,
        "content_date_min": min(all_dates) if all_dates else None,
        "content_date_max": max(all_dates) if all_dates else None,
        "format": "markdown-video-h1-h2",
        **{"total_" + field: sum(g[field] for g in group_stats.values())
           for field in ("videos", "parts", "multi_part_videos", "db_records", "md_files",
                         "completed_records", "failed_records", "input_chars", "output_chars")},
        "total_raw_md_bytes": sum(g["raw_bytes"]["md"] for g in group_stats.values()),
        "groups": group_stats,
        "delta_tags": [],
    }

    return catalogs, polished_module_stats


def _update_polished_metadata(catalog, stats, package, records):
    """Use indexed public rows first. Keep older CSV-only videos in the union."""
    by_key = {(row["source_group"], row["video_id"]): row for record in records.values()
              if (row := record.get("polished_row"))}
    indexed = set(by_key)
    for group in ALLOWED_GROUPS:
        path = catalog / f"polished_{group}.csv"
        if path.is_file():
            with path.open(encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    key = group, row["video_id"]
                    if key in indexed:
                        continue
                    md = row.get("polished_md_rel_path", "")
                    record = records.get(f"{group}:polished:{key[1]}", {})
                    by_key[key] = dict(row, source_group=group, polished_md_path=md,
                                       output_bytes=record.get("file_sizes", {}).get(md, 0))
    modules = stats.setdefault("modules", {})
    old = modules.get("polished", {})
    groups = sorted({g for g, _ in by_key} | set(old.get("groups", {})))
    base_tag = old.get("latest_tag") or package["manifest"]["base_tag"]
    catalogs, module = _polished_module(by_key.values(), groups, base_tag)
    modules["polished"] = module
    stats.setdefault("latest_tags", {})["polished"] = base_tag
    for group, entries in catalogs.items():
        write_csv(catalog / f"polished_{group}.csv", CSV_FIELDNAMES, entries)

# Explicit stream name for callers that handle several streams.
build_polished_stats_and_catalogs = build_stats_and_catalogs


def release_dependency(repo_root: Path, stream: str) -> dict:
    path = repo_root / "catalog" / "releases.json"
    if not path.is_file():
        raise ValueError("catalog/releases.json is required before creating a v2 delta")
    entry = load_release_index(path)["streams"][stream]
    chain = [entry["base"], *entry.get("deltas", [])]
    return dict(base_tag=chain[0]["tag"], parent_tag=chain[-1]["tag"], sequence=len(chain))
