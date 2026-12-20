#!/usr/bin/env python3
"""Detect, package, and publish immutable ASR and polished delta releases."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from archive_common import (
    ALLOWED_GROUPS,
    DEFAULT_MAX_PART_RAW_MB,
    DATE_PREFIX_RE,
    KNOWN_MODULES,
    asr_assets,
    database_assets,
    format_size,
    make_source_url,
    release_asset_notes,
    run_cmd_with_retry,
    sha256_file,
    staged_package,
    validate_manifest,
)
from entity_index import (
    change_operation,
    content_digest,
    entity_key,
    entity_record,
    item_index_initialized,
    load_item_index,
    polished_public_row,
    record_changed,
    write_item_index,
)
from export_policy import verify_text_file_sanitized
from polished_delta import detect_polished_delta, package_polished_delta
from release_metadata import (
    ASR_EXTENSIONS,
    DEFAULT_REPO,
    asr_catalog_row,
    delta_items,
    detected_delta,
    update_repo_metadata,
    write_delta_manifest,
)
from source_snapshot import backup_sqlite_readonly, create_snapshot

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ASR_ROOT = Path("/opt/qwen3-asr-pipeline")


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def extract_upload_date(video_rel_path: str | None, title: str | None) -> str:
    for text in (video_rel_path or "", title or ""):
        m = DATE_PREFIX_RE.match(Path(text.replace("\\", "/")).name)
        if m:
            return m.group(1)
    return ""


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


def list_remote_release_tags(repo: str, root=REPO_ROOT) -> set[str]:
    from publish_state import PublishBackend
    if not shutil.which("gh"):
        raise RuntimeError("GitHub CLI `gh` not found in PATH.")
    return {r["tag_name"] for r in PublishBackend(root, repo).release_pages()}


# ---------------------------------------------------------------------------
# ASR Delta Detection & Packaging
# ---------------------------------------------------------------------------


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
            else:
                sanitize_file(source, target)
        result.append(target)
    return result


def detect_asr_delta(
    asr_root: Path, repo_root: Path, tmp_dir: Path, *, source_db: Path | None = None,
    preserve_published_files: bool = False, new_only: bool = False
) -> dict | None:
    src_db = source_db or (asr_root / "data" / "pipeline.db")
    transcripts_dir = asr_root / "data" / "transcripts"
    if not src_db.is_file() or not transcripts_dir.is_dir():
        raise FileNotFoundError("[asr] UNAVAILABLE: missing upstream database or transcripts")

    snap_db = src_db
    if source_db is None or preserve_published_files:
        snap_db = tmp_dir / "asr_snapshot.db"
        backup_sqlite_readonly(src_db, snap_db, timeout=30)


    previous = load_item_index(repo_root / "catalog/items_asr.jsonl")
    frozen_root = tmp_dir / "asr_files"
    new_items = []
    with closing(sqlite3.connect(snap_db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        for row in con.execute("""
            SELECT id, source_group, video_id, title, video_rel_path, duration_sec,
                   txt_path, srt_path, json_path, asr_status, asr_finished_at
            FROM media_items
            WHERE source_group IN (?,?) AND asr_status = 'done'
            ORDER BY source_group ASC, video_rel_path ASC, video_id ASC
        """, ALLOWED_GROUPS):
            group, vid = row["source_group"], str(row["video_id"])
            if new_only and entity_key(group, "asr", vid) in previous:
                continue
            if preserve_published_files:
                files = {ext + "_file": path for ext in ASR_EXTENSIONS
                         if row[ext + "_path"] and
                         (path := transcripts_dir / group / Path(row[ext + "_path"]).name).is_file()}
            else:
                from export_policy import completed_transcripts
                files = completed_transcripts(row, transcripts_dir)
            content = dict(video_id=vid, title=str(row["title"] or ""), duration_sec=float(row["duration_sec"] or 0),
                           asr_status=row["asr_status"])
            record = entity_record(group, "asr", vid, content, list(files.values()), transcripts_dir,
                                   file_prefix="data/transcripts/", duration_sec=content["duration_sec"])
            operation = change_operation(record, previous)
            if not operation:
                continue
            frozen = freeze_files(list(files.values()), transcripts_dir, frozen_root, preserve_bytes=True)
            for path in frozen:
                raw = path.read_bytes()
                verify_text_file_sanitized(path, raw)
                if hashlib.sha256(raw).hexdigest() != record["files"][f"data/transcripts/{group}/{path.name}"]:
                    raise RuntimeError("Transcript changed during snapshot")
            finished = str(row["asr_finished_at"] or "")
            date = extract_upload_date(row["video_rel_path"], row["title"]) or finished[:10]
            new_items.append({
                **content, "row_id": int(row["id"]), "group": group,
                "video_rel_path": str(row["video_rel_path"] or ""), "asr_finished_at": finished,
                "upload_date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "json_file": None, **dict(zip(files, frozen)),
                "entity_record": record, "operation": operation,
            })
    dates = [item["upload_date"] for item in new_items]
    return detected_delta(repo_root, "asr", dates, items=new_items, snapshot_db=snap_db)


def write_delta_notes(out_dir, manifest, base_tag, title, coverage):
    stream, tag, repo = manifest["modules"][0], manifest["tag"], manifest["repo"]
    date_start, date_end = manifest["date_range"]["start"], manifest["date_range"]["end"]
    database = "SQLite" if stream == "asr" else "biliyt.db 与 FTS5"
    light_bytes = sum(a["archive_bytes"] for a in manifest["assets"] if a["tier"] == "light")
    full_bytes = manifest["total_archive_bytes"]
    notes = [
        f"## {title}",
        "",
        f"- **Tag**：`{tag}`",
        "- **恢复器要求**：使用支持 manifest v2、CHANGES.jsonl 与发布依赖链的当前 scripts/restore.py。",
        f"- **类型**：增量补充（基线：[`{base_tag}`](https://github.com/{repo}/releases/tag/{base_tag})）",
        f"- **时间跨度**：`{date_start}` ~ `{date_end}`",
        *coverage,
        "",
        "### 快速下载与还原",
        "",
        "```bash",
        f"# 一键还原最新基线 + 全部增量（自动合并 {database}）",
        f"python scripts/restore.py --modules {stream} --preset light",
        "",
        "# 仅拉取本期增量并合入已有 data/",
        f"python scripts/restore.py --tag {tag} --preset light  # {format_size(light_bytes)}",
        f"python scripts/restore.py --tag {tag} --preset full   # {format_size(full_bytes)}",
        "```",
        "",
        *release_asset_notes(manifest, "完整在线目录"),
    ]
    (out_dir / "RELEASE_NOTES.md").write_text("\n".join(notes) + "\n", encoding="utf-8")


@staged_package
def package_asr_delta(delta, *, tag, base_tag, repo, out_dir, max_part_raw_mb, compresslevel):
    from export_policy import export_asr_db

    items = delta["items"]
    date_start, date_end = delta["date_start"], delta["date_end"]
    changes, files = {}, {g: {} for g in delta["groups"]}
    catalogs = defaultdict(list)
    sizes = defaultdict(lambda: dict.fromkeys(ASR_EXTENSIONS, 0))
    for item in items:
        group = item["group"]
        name = Path(item["video_rel_path"].replace(chr(92), "/")).name
        paths = dict(video_path=f"videos/{group}/{name}", video_rel_path=name)
        for ext in ASR_EXTENSIONS:
            file = item[ext + "_file"]
            arc = f"data/transcripts/{group}/{file.name}" if file else None
            paths[ext + "_path"] = arc
            if file and arc not in files[group]:
                verify_text_file_sanitized(file)
                files[group][arc] = (file, ext)
                sizes[group][ext] += file.stat().st_size
        changes[item["row_id"]] = item, paths
        catalogs[group].append(asr_catalog_row(group, item["video_id"], item["upload_date"], item["title"],
                                               item["duration_sec"], paths, item["asr_status"], item["asr_finished_at"]))

    assets = list(asr_assets(out_dir, files, compresslevel, max_part_raw_mb * 1024**2, tag=tag))
    with tempfile.TemporaryDirectory(prefix="wmz_asr_db_") as td:
        suffix = tag.removeprefix("asr-delta-").replace(".", "-")
        delta_db = Path(td) / f"asr_pipeline-{suffix}.db"
        export_asr_db(delta["snapshot_db"], delta_db, items[0]["txt_file"].parent.parent,
                      ALLOWED_GROUPS, changes=changes)

        assets.extend(database_assets(out_dir, "asr", delta_db, compresslevel, tag=tag))

    manifest, change_records = write_delta_manifest("asr", tag, repo, delta, assets, out_dir)
    total_hours = sum(it["duration_sec"] for it in items) / 3600.0
    title = f"[ASR · 增量] {date_start} ~ {date_end}"
    coverage = [
        f"- **内容说明**：覆盖本期新增的 **{len(items)} 条有声视频**（共 **{total_hours:.2f} 小时**）的 Qwen3-ASR 语音转录产物（`.txt` / `.srt` / 词级 `.json`）与脱敏增量库。",
        "",
        "### 覆盖统计",
        "",
        "| 日期 | 分组 | 视频 ID | 标题 | 时长（分钟） |",
        "| --- | --- | --- | --- | ---: |",
    ]
    for it in items:
        url = make_source_url(it["group"], it["video_id"])
        coverage.append(
            f"| {it['upload_date']} | `{it['group']}` | [`{it['video_id']}`]({url}) | "
            f"{it['title']} | {it['duration_sec'] / 60.0:.1f} |"
        )
    write_delta_notes(out_dir, manifest, base_tag, title, coverage)

    return dict(module="asr", change_records=change_records, tag=tag, title=title, out_dir=out_dir,
                manifest=manifest, date_start=date_start, date_end=date_end, item_count=len(items),
                duration_hours=round(total_hours, 2), csv_rows_by_group=dict(catalogs), added_bytes_by_group=dict(sizes))



def check_staged_rows(destination, manifest, changes):
    """Exercise a standalone polished delta against an empty v2 baseline."""
    if manifest.get("modules") != ["polished"] or manifest.get("release_type") != "delta":
        return
    from export_policy import export_polished_db
    from restore import main_database_path, merge_delta_sqlite_db
    main = main_database_path(destination, "polished")
    export_polished_db([], main, ALLOWED_GROUPS)
    for path in sorted((main.parent / "deltas").glob("*.db")):
        merge_delta_sqlite_db(path.relative_to(destination).as_posix(), destination, "polished", db_schema_version=2)
    expected = {(r["group"], r["item_id"]): polished_public_row(r["polished_row"]) for r in changes or ()}
    if not expected or len(expected) != len(changes):
        raise RuntimeError("Polished delta merge requires unique changes")
    with closing(sqlite3.connect(main)) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT * FROM polished_documents"):
            if expected.pop((row["source_group"], row["video_id"]), None) != polished_public_row(dict(row)):
                raise RuntimeError("Polished delta merge row mismatch")
    if expected:
        raise RuntimeError("Polished delta merge change set mismatch")


def smoke_verify_release(out_dir: Path, repo_root: Path) -> None:
    """Exercise the full offline restore path in an isolated destination."""
    from restore import restore_single_release
    with tempfile.TemporaryDirectory(prefix="wmz_smoke_") as td:
        try:
            result = restore_single_release(repo=DEFAULT_REPO, tag="latest", work_dir=out_dir, dest_dir=Path(td),
                                            preset="full", groups=None, modules=None, tiers=None, online=False,
                                            skip_verify=False, list_only=False, staged=True, check_rows=check_staged_rows)
            if result.status not in ("applied", "saved_only"):
                raise ValueError("No matching assets")
        except Exception as exc:
            raise RuntimeError(f"Offline restore smoke test FAILED for {out_dir.name}: {exc}") from exc


def git_sync_main(repo_root: Path) -> None:
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo_root,
                                     text=True, stderr=subprocess.PIPE).strip()
    if status:
        raise RuntimeError(f"Refusing to publish with dirty git working tree in {repo_root}:\n{status}")
    run_cmd_with_retry(["git", "pull", "--ff-only", "origin", "main"],
                       cwd=repo_root, label="git pull --ff-only origin main")


def bootstrap_changes(folder, descriptor):
    path = folder / "CHANGES.jsonl"
    raw = path.read_bytes()
    # Older Windows checkouts may still contain CRLF despite the repository's eol=lf.
    pin = descriptor["sha256"]
    if hashlib.sha256(raw).hexdigest() != pin:
        uniform = raw.count(b"\r\n") == raw.count(b"\n")
        raw = raw.replace(b"\r\n", b"\n")
        if not uniform or hashlib.sha256(raw).hexdigest() != pin:
            raise ValueError("Bootstrap changes digest mismatch")
    if descriptor["name"] != path.name:
        raise ValueError("Bootstrap changes name mismatch")
    return load_item_index(path, raw=raw)




def bootstrap_indexes(published_root: Path, repo_root: Path, wanted: set[str]) -> None:
    """Seed ASR or polished fingerprints from a matching complete published restore."""
    from archive_common import ALLOWED_GROUPS, load_release_index
    from entity_index import build_baseline_records
    from export_policy import validate_file_path
    from restore import asset_owns_path, check_write_target, load_restore_state, require_main_database

    published_root = Path(published_root).resolve()
    state_path = published_root / ".weimingzi-restore.json"
    if not state_path.is_file():
        raise ValueError("Bootstrap requires .weimingzi-restore.json from a full published restore")
    state = load_restore_state(state_path)
    index = load_release_index(repo_root / "catalog/releases.json")

    def matches_index(records, expected, partial=False):
        actual = {r["entity_key"]: r for r in records}
        return (
            (partial or len(actual) == len(expected))
            and expected.keys() <= actual.keys()
            and all(not record_changed(actual[k], row) for k, row in expected.items())
        )

    to_write = {}
    for stream in wanted:
        if stream not in KNOWN_MODULES:
            raise ValueError(f"Unsupported bootstrap stream: {stream}")
        entry = index["streams"][stream]
        chain = [entry["base"], *entry.get("deltas", [])]
        for release in chain:
            restored = state.get("releases", {}).get(release["tag"], {})
            if restored.get("manifest_sha256") != release["manifest_sha256"]:
                raise ValueError(f"Bootstrap restore is missing indexed release {release['tag']} or its manifest pin differs")
            if restored.get("preset") != "full" or not set(ALLOWED_GROUPS).issubset(restored.get("groups", [])):
                raise ValueError(f"Bootstrap requires full preset and both creator groups for {release['tag']}")
        db = require_main_database(published_root, stream, 2 if stream == "polished" else 1)
        chain_tags = {release["tag"] for release in chain}
        extra_tags = {tag for tag in state.get("releases", {}) if tag.startswith(stream + "-")} - chain_tags
        if extra_tags:
            raise ValueError("Bootstrap restore contains releases outside the current indexed chain: " + ", ".join(sorted(extra_tags)))

        expected, legacy = {}, None
        for release in chain:
            tag = release["tag"]
            folder = repo_root / "manifests" / tag
            control = (folder / "MANIFEST.json").read_bytes()
            if hashlib.sha256(control).hexdigest() != release["manifest_sha256"]:
                raise ValueError(f"Bootstrap {stream} manifest digest mismatch")
            manifest = validate_manifest(json.loads(control))
            if manifest["tag"] != tag:
                raise ValueError("Bootstrap manifest tag mismatch")
            if stream != "polished" and not manifest.get("changes"):
                expected.clear()
                legacy = tag
                continue
            for key, row in bootstrap_changes(folder, manifest["changes"]).items():
                if row.get("operation") == "remove":
                    expected.pop(key, None)
                else:
                    expected[key] = dict(row, last_release_tag=tag)
        head = chain[-1]["tag"]
        if legacy:
            with tempfile.TemporaryDirectory(prefix="wmz_bootstrap_") as td:
                scratch = Path(td)
                (scratch / "catalog").mkdir()
                shutil.copy2(repo_root / "catalog/releases.json", scratch / "catalog/releases.json")
                result = detect_asr_delta(
                    published_root,
                    scratch,
                    scratch,
                    source_db=db,
                    preserve_published_files=True,
                )
                records = [
                    dict(item["entity_record"], last_release_tag=legacy)
                    for item in delta_items(result or {})
                ]
        else:
            def restored_file(group, arc):
                path = published_root / validate_file_path(arc)
                owner = dict(module=stream, group=group, kind="text")
                if not asset_owns_path(owner, arc, False) or not check_write_target(path):
                    raise ValueError(f"Bootstrap {stream} files are missing or outside their group")
                if stream == "polished":
                    return path
                raw = path.read_bytes()
                verify_text_file_sanitized(path, raw)
                return raw

            records = build_baseline_records(stream, db, restored_file, head)
        if not matches_index(records, expected, partial=legacy is not None):
            raise ValueError(f"Bootstrap {stream} content differs from published fingerprints")
        for record in records:
            if record["entity_key"] in expected:
                record["last_release_tag"] = expected[record["entity_key"]]["last_release_tag"]
        target = repo_root / "catalog" / f"items_{stream}.jsonl"
        if item_index_initialized(target):
            existing = load_item_index(target)
            if stream != "polished" or all(record.get("polished_row") for record in existing.values()):
                continue
            if not matches_index(records, existing):
                raise ValueError("Legacy polished index differs from the verified published restore")
            records = [
                dict(existing[r["entity_key"]], polished_row=r["polished_row"])
                for r in records
            ]
        to_write[stream] = target, records, head
    for stream, (target, records, head) in to_write.items():
        if target.is_file():
            backup = repo_root / ".state/index-backups" / sha256_file(target) / target.name
            backup.parent.mkdir(parents=True, exist_ok=True)
            if not backup.exists():
                shutil.copyfile(target, backup)
            if sha256_file(backup) != sha256_file(target):
                raise RuntimeError("Index backup verification failed")
        write_item_index(target, records)
        log(f"Bootstrapped {len(records)} {stream} entity fingerprints from verified offline restore at {head}")


def prepare_delta_inputs(asr_root: Path, wanted: set[str], dest: Path, *, parallel=False):
    """Freeze the ASR database before detection; polished snapshots its own inputs."""
    databases = {"asr": asr_root / "data/pipeline.db"} if "asr" in wanted else {}
    databases = {name: path for name, path in databases.items() if path.is_file()}

    def discover():
        return {}

    snapshot = create_snapshot(
        databases,
        discover,
        dest,
        buffer={},
        overlap_db=None,
    )
    metadata = snapshot.public_metadata(content_digest)
    return snapshot.databases, metadata


def input_counts(database, stream):
    if not database or not database.is_file():
        return 0, 0
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        table, field, done = (
            ("videos", "status", "completed") if stream == "polished"
            else ("media_items", "asr_status", "done")
        )
        return db.execute(
            f"SELECT count(*),count(*) FILTER (WHERE {field} IS NOT ?) FROM {table} "
            "WHERE source_group IN (?,?)",
            (done, *ALLOWED_GROUPS),
        ).fetchone()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Detect, package, and publish immutable ASR and polished delta releases."
    )
    parser.add_argument(
        "--module", "--modules", dest="modules", nargs="+", default=["all"],
        choices=("all", *KNOWN_MODULES),
        help="Streams to check/package (default: all = asr polished).",
    )
    for flag, default, label in (
        ("--asr-root", DEFAULT_ASR_ROOT, "Upstream qwen3-asr-pipeline"),
        ("--polish-root", Path("/opt/asr-polish"), "Upstream polished workspace"),
        ("--repo-root", REPO_ROOT, "Local weimingzi_archive clone"),
    ):
        parser.add_argument(flag, type=Path, default=default, help=f"{label} root (default: {default}).")
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repository slug (default: {DEFAULT_REPO}).")
    parser.add_argument("--dist-root", type=Path, help="Staging directory for .tar.gz assets (default: <repo-root>/release_dist).")
    parser.add_argument("--max-part-raw-mb", type=int, default=DEFAULT_MAX_PART_RAW_MB,
                        help=f"Split parts above this raw MB (default: {DEFAULT_MAX_PART_RAW_MB}).")
    parser.add_argument("--level", type=int, default=6, choices=range(1, 10))
    parser.add_argument("--wait-lock-sec", type=int, default=600,
                        help="Max seconds to wait for the ASR lock (default: 600).")
    parser.add_argument("--parallel", action="store_true",
                        help="Overlap ASR and polished detection, packaging and offline verification.")
    parser.add_argument("--new-only", action="store_true", help="Skip updates to existing ASR entities.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview changes without publishing; temporary snapshots are created.")
    parser.add_argument("--publish", action="store_true",
                        help="Publish verified assets, then update, commit and push metadata.")
    parser.add_argument("--skip-git-pull", action="store_true", help="Skip initial git pull --ff-only origin main.")
    parser.add_argument("--keep-dist", action="store_true", help="Keep staging artifacts after publishing.")
    parser.add_argument("--bootstrap-from", type=Path, metavar="PUBLISHED_RESTORE_ROOT",
        help="Initialize ASR or polished indexes from a matching full offline restore.")
    parser.add_argument("--allow-uninitialized-index", action="store_true",
        help="Explicitly replay all currently available entities when indexes are not initialized.")
    args = parser.parse_args()
    if args.dry_run and (args.publish or args.bootstrap_from):
        parser.error("--dry-run cannot be combined with --publish or --bootstrap-from")
    if args.bootstrap_from and args.publish:
        parser.error("--bootstrap-from is a separate offline metadata operation")
    repo_root: Path = args.repo_root.resolve()
    dist_root: Path = (args.dist_root or (repo_root / "release_dist")).resolve()
    wanted = set(KNOWN_MODULES) if "all" in args.modules else set(args.modules)

    from publish_state import publication_session, publish_packages
    session = publication_session(repo_root, args.repo, wanted if args.publish else set())
    with session if args.publish or args.bootstrap_from else nullcontext() as journal:
        if args.bootstrap_from:
            bootstrap_indexes(args.bootstrap_from, repo_root, wanted)
            return 0
        if args.publish and not args.skip_git_pull:
            git_sync_main(repo_root)
        uninitialized = [
            stream for stream in sorted(wanted)
            if not item_index_initialized(repo_root / "catalog" / f"items_{stream}.jsonl")
            and (stream != "polished" or (args.polish_root / ".data/state.db").is_file())
        ]
        if uninitialized:
            log("Fingerprint indexes uninitialized: " + ", ".join(uninitialized) + "; first run would replay all available content.")
            if not args.dry_run and not args.allow_uninitialized_index:
                raise ValueError("Initialize fingerprints from published offline assets or explicitly pass --allow-uninitialized-index to replay available content.")

        if not args.dry_run:
            wait_for_upstream_locks(
                [Path("/opt/biliyt-asr-job/runtime/.job.lock")],
                timeout_sec=args.wait_lock_sec,
            )

        json.loads((repo_root / "catalog/stats.json").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory(prefix="wmz_delta_snap_") as snap_td:
            snap_dir = Path(snap_td)
            parallel = args.parallel and len(wanted) > 1
            workers = min(4, max(2, (os.cpu_count() or 1) - 1))
            with ProcessPoolExecutor(max_workers=workers) if parallel else nullcontext() as pool:
                def schedule(func, *args, **kwargs):
                    return pool.submit(func, *args, **kwargs).result if pool else partial(func, *args, **kwargs)

                polished = (
                    schedule(detect_polished_delta, args.polish_root, repo_root, snap_dir / "polished", parallel=parallel)
                    if "polished" in wanted else None
                )
                databases, snapshot_meta = prepare_delta_inputs(
                    args.asr_root, wanted, snap_dir / "inputs", parallel=parallel
                )
                asr_delta = (
                    detect_asr_delta(
                        args.asr_root,
                        repo_root,
                        snap_dir,
                        source_db=databases.get("asr"),
                        new_only=args.new_only,
                    )
                    if "asr" in wanted else None
                )
                pol_delta = polished() if polished else None

            for stream, change in (("asr", asr_delta), ("polished", pol_delta)):
                ops = [item.get("operation", "add") for item in delta_items(change or {})]
                status = "CHANGED" if ops else "UNCHANGED"
                database = (
                    snap_dir / "polished/inputs/db/polished_state.db"
                    if stream == "polished" else databases.get("asr")
                )
                checked, unfinished = input_counts(database, stream)
                log(f"[{stream}] {status} checked={checked} unfinished={unfinished} added={ops.count('add')} "
                    f"updated={ops.count('update')} removed={ops.count('remove')} errors=0")
            if asr_delta is not None:
                asr_delta["source_snapshot"] = snapshot_meta
            if asr_delta is None and pol_delta is None:
                log("No changed ASR or polished entities detected. Nothing to publish.")
                return 0

            streams = {
                "asr": (asr_delta, package_asr_delta),
                "polished": (pol_delta, package_polished_delta),
            }
            remote_tags = list_remote_release_tags(args.repo, repo_root) if args.publish else set()
            tags = {
                name: pick_unique_delta_tag(
                    name, delta["date_start"], delta["date_end"], repo_root, remote_tags
                )
                for name, (delta, _) in streams.items() if delta
            }
            if pol_delta:
                log(f"[polished] Detected {len(pol_delta['items'])} added/updated entity(s) -> tag {tags['polished']}")
            if asr_delta:
                log(f"[asr] Detected {len(asr_delta['items'])} new transcript(s) "
                    f"({asr_delta['date_start']} ~ {asr_delta['date_end']}) -> tag {tags['asr']}")

            if args.dry_run:
                log("Dry-run complete; temporary snapshots discarded, repository metadata and publication untouched.")
                return 0

            def build(name):
                delta, package = streams[name]
                return package(
                    delta,
                    tag=tags[name],
                    base_tag=delta["dependency"]["base_tag"],
                    repo=args.repo,
                    out_dir=dist_root / tags[name],
                    max_part_raw_mb=args.max_part_raw_mb,
                    compresslevel=args.level,
                )

            def verify(package):
                log(f"Staged {package['tag']} at {package['out_dir']}: {len(package['manifest']['assets'])} asset(s), "
                    f"{format_size(package['manifest']['total_raw_bytes'])} -> "
                    f"{format_size(package['manifest']['total_archive_bytes'])}")
                smoke_verify_release(package["out_dir"], repo_root)
                log(f"[OK] Offline restore smoke verification passed for {package['tag']}")

            with ThreadPoolExecutor(len(tags)) if parallel and len(tags) > 1 else nullcontext() as workers:
                run = workers.map if workers else map
                packages = list(run(build, tags))
                list(run(verify, packages))
                built = dict(zip(tags, packages))

        if not args.publish:
            log("Package-only mode complete (pass --publish to commit, push, and publish Releases).")
            return 0

        publish_packages(
            packages,
            repo_root,
            args.repo,
            lambda root: update_repo_metadata(root, built.get("asr"), built.get("polished")),
            keep_dist=args.keep_dist,
            session=journal,
        )
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"FAILED errors=1: {exc}", file=sys.stderr)
        raise SystemExit(1)
