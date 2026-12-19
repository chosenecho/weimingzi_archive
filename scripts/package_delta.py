#!/usr/bin/env python3
"""Automated immutable time-range delta packager & publisher for weimingzi_archive.

Pure Python 3.10+ standard library implementation.
Designed for unattended weekly (or on-demand) execution on ECS or local hosts:

1. Compares content and file fingerprints in catalog/items_*.jsonl; CSV remains
   the public browsing catalog. Uninitialized indexes require explicit replay.
2. Enforces a hardcoded creator whitelist (`bili_23191782`, `yt_wujixuanshi`).
3. Takes read-only SQLite backups of upstream `pipeline.db` and `biliyt.db`
   (optionally waiting for upstream lock files first).
4. Packages immutable time-range delta releases:
   - `asr-delta-YYYY.MM.DD-YYYY.MM.DD[-rN]`
   - `archive-delta-YYYY.MM.DD-YYYY.MM.DD[-rN]`
   with standalone sanitized delta DBs under `data/db/deltas/*.db` so base DBs
   are never overwritten and `scripts/restore.py` merges them automatically.
5. Enforces fail-closed sanitization checks + offline `restore.py` smoke tests
   before touching git or GitHub.
6. Publishes through the recoverable publish_state transaction; public verified
   assets precede committing the isolated metadata snapshot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import marshal
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from contextlib import closing, nullcontext
from source_snapshot import backup_sqlite_readonly, create_snapshot

from archive_schema import SUPPLEMENTAL, CATALOG_FIELDS, PARENTS, parent_oid, DELTA_DDL as BILIYT_DDL, comment_catalog, public_columns, post_row, video_row, copy_archive_tables, rebuild_archive_fts
from export_policy import encode_comments, render_comments, validate_text_rows, verify_text_file_sanitized
from archive_common import (
    KNOWN_MODULES,
    validate_manifest, atomic_write_json, staged_package,
    release_asset_notes,
    ALLOWED_GROUPS, GROUP_PLATFORMS, EXCLUDED_EXTENSIONS, classify_archive_file as classify_archive_file, DATE_PREFIX_RE,
    archive_assets, asr_assets, classify_group_files,
    DEFAULT_MAX_PART_RAW_MB,
    database_assets,
    make_source_url,
    format_size,
    run_cmd_with_retry,
    sha256_file,
)
from entity_index import (ArchivePaths, is_comment, comment_stem, comment_keys, comment_batches, comment_stats, change_operation, choose_changes, content_digest,
    load_item_index, item_index_initialized, write_item_index, entity_key, entity_record, record_changed,
    polished_public_row)
from release_metadata import ASR_EXTENSIONS, asr_catalog_row, DEFAULT_REPO, delta_items, detected_delta, update_repo_metadata, write_delta_manifest
from polished_delta import detect_polished_delta, package_polished_delta

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ASR_ROOT = Path("/opt/qwen3-asr-pipeline")
DEFAULT_BILIYT_ROOT = Path("/opt/biliyt")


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


def export_archive_snapshot(source: Path, destination: Path, *, tables=(*PARENTS, "comments"), carriers=None) -> None:
    """Use the same explicit public SQL schema for detection and packaging."""
    from export_policy import sanitize_database
    with closing(sqlite3.connect(destination, uri=True)) as db, db:
        db.execute("BEGIN")
        for ddl in BILIYT_DDL:
            db.execute(ddl)
        copy_archive_tables(db, source, ALLOWED_GROUPS, tables, carriers=carriers)
        sanitize_database(db)


def archive_video_files(directory: Path, rows, buffer=()) -> dict[str, list[Path]]:
    """Index one creator's inventory once, using the same ownership rules as the base."""
    from export_policy import archive_inventory

    paths = dict(archive_inventory(directory))
    for path in buffer:
        if path.is_relative_to(directory) and path.name.lower() != "cookies.txt":
            paths[path.relative_to(directory).as_posix()] = path
    index = ArchivePaths(paths)
    return {row["video_id"]: sorted(paths[name] for name in index.video("", row)) for row in rows}


def published_video_files(root, group, pinned):
    """Use the historical file set, even when current discovery would assign more files."""
    from export_policy import validate_file_path
    from restore import check_write_target

    prefix = f"data/archive/{GROUP_PLATFORMS[group]}/{group}/"
    paths = []
    for name in pinned:
        validate_file_path(name)
        if not name.startswith(prefix) or is_comment(name):
            raise ValueError(f"Bootstrap archive file outside video scope: {name}")
        path = root / name.removeprefix("data/archive/")
        if not check_write_target(path):
            raise ValueError(f"Bootstrap archive content differs: missing {name}")
        paths.append(path)
    return paths


class CommentCache:
    """Local hints for exact repeats of previously unchanged, SQL-only carriers."""

    def __init__(self, root, previous, snapshot, source):
        self.path = root / ".state/comment-digests.json"
        self.previous = previous
        self.current = set()
        self.hits = 0
        code = [sha256_file(path) for path in sorted(Path(__file__).parent.glob("*.py"))]
        self.version = hashlib.sha256(marshal.dumps((sys.version, os.linesep, sqlite3.sqlite_version, code), 2)).digest()
        try:
            saved = json.loads(self.path.read_bytes())
            self.saved = set(saved) if isinstance(saved, list) else set()
        except (OSError, ValueError, TypeError, RecursionError):
            self.saved = set()

        # Only a frozen CLI backup can attest to the entire SQL input. Bind the
        # proof to the actual parsed index, not a second read that could race it.
        # Views and virtual tables may read state outside the frozen backup.
        if snapshot:
            with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("""SELECT 1 FROM sqlite_master WHERE lower(name) IN
                        ('videos','articles','dynamics','comments') AND
                        (type != 'table' OR upper(sql) LIKE 'CREATE VIRTUAL%')""").fetchone():
                    snapshot = None
        self.proof = None
        if snapshot:
            payload = marshal.dumps((self.version, snapshot, previous), 2)
            self.proof = "snapshot:" + hashlib.sha256(payload).hexdigest()
        self.repeat = self.proof is not None and self.proof in self.saved

    def skip(self, key, columns, rows):
        group, kind, oid = key
        old = self.previous.get(f"{group}:comments:{kind}:{oid}")
        # Exclude only the surrogate ID. Never deserialize Python objects from disk.
        digest = hashlib.sha256(marshal.dumps(columns[1:], 2))
        for row in rows:
            digest.update(marshal.dumps(row[1:], 2))
        payload = marshal.dumps((self.version, key, digest.digest(), old), 2)
        self.digest = hashlib.sha256(payload).hexdigest()
        if old is None or self.digest not in self.saved:
            return False
        self.current.add(self.digest)
        self.hits += 1
        return True

    def save(self, changed):
        if self.repeat:
            log(f"[archive] Comment cache hits: {len(self.saved) - 1}")
            return
        if self.proof and not changed:
            self.current.add(self.proof)
        if self.current != self.saved:
            try:
                atomic_write_json(self.path, sorted(self.current))
            except OSError:
                log("[archive] Cannot write local comment cache")
        log(f"[archive] Comment cache hits: {self.hits}")


def changed_carriers(entries, comments=()):
    keys = {(c["group"], c["carrier_kind"], c["oid"]) for c in comments}
    for table, (kind, _, _) in PARENTS.items():
        for item in entries[table]:
            row = item["row"]
            # Video IDs without an aid are not platform comment identifiers.
            if kind != "video" or row.get("aid"):
                keys.add((row["target_id"], kind, parent_oid(table, row)))
    return keys


def copy_threads(db, carriers):
    columns = ",".join(public_columns(db, "comments"))
    db.executemany(f"INSERT OR REPLACE INTO main.comments ({columns}) SELECT {columns} FROM source.comments "
                   "WHERE target_id=? AND carrier_kind=? AND oid=?", sorted(carriers))
    db.execute("DELETE FROM main.sqlite_sequence WHERE seq=0")


def project_comments(db, frozen):
    """Read matching frozen tables in place. Never project extra columns or custom collations."""
    db.execute("ATTACH DATABASE ? AS source", (frozen.resolve().as_uri() + "?mode=ro",))
    match = db.execute("""SELECT 1 FROM main.sqlite_master a JOIN source.sqlite_master b ON a.sql=b.sql
                          WHERE a.type='table' AND a.name='comments' AND b.type='table' AND b.name=a.name""")
    if not match.fetchone():
        return False
    # Only the fixed creator constants enter the view definition. SQLite views cannot take parameters.
    db.execute(f"CREATE TEMP VIEW comments AS SELECT * FROM source.comments WHERE target_id IN {ALLOWED_GROUPS}")
    return True


def thread_changes(con, keys, frozen_root, previous, cache, carrier_files=None):
    generated_only = carrier_files is None
    comments = []
    batches = comment_batches(con, keys, cache, selected=True, validate=validate_text_rows if generated_only else None)
    for (grp, kind, oid), rows, canonical in batches:
        files = [] if generated_only else list(carrier_files.get((grp, kind, oid), []))
        digest = None
        if generated_only:
            stem = comment_stem(grp, kind, oid)
            digest, text = encode_comments(canonical)
            outputs = render_comments(rows, [stem + ".json", stem + ".md"], json_text=text)
        else:
            generated = frozen_root / GROUP_PLATFORMS[grp] / grp / "comments"
            files = sorted(set(files) | {path for path in generated.glob(f"{kind}-{oid}.comments.*") if path.is_file()})
        record = entity_record(grp, "comments", f"{kind}:{oid}", rows, outputs if generated_only else files,
            frozen_root, digest=digest, file_prefix="data/archive/", carrier_kind=kind, oid=oid)
        operation = change_operation(record, previous)
        if not operation:
            if cache:
                cache.current.add(cache.digest)
            continue
        if generated_only:
            for arc, data in outputs.items():
                path = frozen_root / arc.removeprefix("data/archive/")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                files.append(path)
        record["comment_stats"] = comment_stats(rows)
        comments.append({"group":grp, "carrier_kind":kind, "oid":oid,
                         "files":files, "entity_record":record, "operation":operation})
    return comments


def frozen_threads(source, keys, root, previous, cache):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        comments = thread_changes(con, keys, root, previous, cache)
    return comments, cache.current if cache else (), cache.hits if cache else 0


def schedule_threads(con, files, root, previous, cache, source, pool, early=False):
    keys = comment_keys(con, files)
    jobs = []
    # Restrict concurrent writes to disjoint, case-insensitively unique filenames.
    if (source and len(keys) >= 96
            and all(isinstance(v, str) and v.isascii() and v.isalnum() for _, k, o in keys for v in (k, o))
            and len({(g, k.lower(), o.lower()) for g, k, o in keys}) == len(keys)):
        from copy import copy
        # Shorter jobs let free workers start while ASR and Polished are still running.
        parts = 12 if len(keys) >= 384 else 3
        local_parts = 1 if early or parts == 3 else 3
        size = (len(keys) + parts - 1) // parts
        first = local_parts * size
        for start in range(first, len(keys), size):
            part = keys[start:start + size]
            names = (f"{g}:comments:{k}:{o}" for g, k, o in part)
            prior = {name: previous[name] for name in names if name in previous}
            local = copy(cache)
            if local:
                local.previous, local.current = prior, set()
            jobs.append(pool.submit(frozen_threads, source, part, root, prior, local))
        keys = keys[:first]
    return keys, jobs, root


def detect_threads(con, files, root, previous, cache, generated, source, pool, pending=None):
    keys, jobs, output = pending or schedule_threads(con, files, root, previous, cache, source, pool)
    comments = thread_changes(con, keys, root, previous, cache, None if generated else files)
    for job in jobs:
        changed, current, hits = job.result()
        # Early workers write outside the frozen input tree until source verification finishes.
        if output != root:
            for item in changed:
                for i, path in enumerate(item["files"]):
                    dest = root / path.relative_to(output)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    item["files"][i] = path.replace(dest)
        comments.extend(changed)
        if cache:
            cache.current.update(current)
            cache.hits += hits
    return comments


def start_archive(raw_db, digest, files, repo, tmp, enabled, pool):
    if any(is_comment(key) for key in files):
        return
    previous = load_item_index(repo / "catalog/items_archive.jsonl")
    cache = CommentCache(repo, previous, digest, raw_db) if enabled else None
    snap = tmp / "biliyt_snapshot.db"
    export_archive_snapshot(raw_db, snap, tables=(*PARENTS, *SUPPLEMENTAL))
    pending = None
    if not (cache and cache.repeat):
        with closing(sqlite3.connect(snap.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            if project_comments(con, raw_db):
                # Include parents without SQL rows so clearing a thread still emits a change.
                con.row_factory = sqlite3.Row
                parents = {(row["target_id"], kind, parent_oid(table, dict(row)))
                           for table, (kind, key, alt) in PARENTS.items()
                           for row in con.execute(f"SELECT target_id,{key},{alt or 'NULL'} FROM {table}")}
                pending = schedule_threads(con, parents, tmp / "early", previous, cache, raw_db, pool, True)
    return previous, cache, pending


def explicit_removals(raw_db, previous):
    """Optional upstream deletion events. Missing rows never imply a deletion."""
    with closing(sqlite3.connect(raw_db.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        if not source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='favorite_removals'").fetchone():
            return
        removed = set()
        for group, media, bvid in source.execute("SELECT target_id,media_id,bvid FROM favorite_removals"):
            if group not in ALLOWED_GROUPS:
                continue
            if not media:
                raise ValueError("Missing favorite removal key")
            kind = "favorite_item" if bvid else "favorite"
            target = entity_key(group, kind, f"{media}:{bvid}" if bvid else media)
            prefix = entity_key(group, "favorite_item", str(media) + ":")
            for key in previous:
                if key in removed or not (key == target or (not bvid and key.startswith(prefix))):
                    continue
                removed.add(key)
                item = previous[key]
                child = item["entity_type"] == "favorite_item"
                table = "favorite_items" if child else "favorites"
                vid = item["item_id"].split(":", 1)[1] if child else None
                if source.execute(f"SELECT 1 FROM {table} WHERE target_id=? AND media_id=?" +
                                  (" AND bvid=?" if child else ""), (group, media, vid) if child else (group, media)).fetchone():
                    raise ValueError("Conflicting favorite removal and active row")
                yield dict(group=group, table=table, files=[], operation="remove",
                           entity_record=dict(item, media_id=media, bvid=vid))


def detect_archive_delta(
    biliyt_root: Path, repo_root: Path, tmp_dir: Path, *,
    source_db: Path | None = None, downloads_root: Path | None = None,
    preserve_published_files: bool = False, sanitized_snapshot: bool = False, buffer=None, comment_cache=False, snapshot_digest=None, pool=None, early=None, new_only=False,
    published_records=None, published_db=None,
) -> dict | None:
    src_db = source_db or (biliyt_root / "state" / "biliyt.db")
    dl_root = downloads_root or (biliyt_root / "downloads")
    if not src_db.is_file():
        raise FileNotFoundError("[archive] UNAVAILABLE: missing upstream database")

    buffer = buffer or {}
    raw_db = src_db
    if not sanitized_snapshot:
        raw_db = tmp_dir / "biliyt_raw_snapshot.db"
        backup_sqlite_readonly(src_db, raw_db, timeout=30)
    snap_db = tmp_dir / "biliyt_snapshot.db"
    cache = pending = None
    if early:
        previous, cache, pending = early
    else:
        previous = load_item_index(repo_root / "catalog" / "items_archive.jsonl")
        export_archive_snapshot(raw_db, snap_db, tables=(*PARENTS, *SUPPLEMENTAL))
    parents = {table: [] for table in PARENTS}
    parent_dates = {}

    with closing(sqlite3.connect(snap_db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        by_group = {}
        for table, (kind, key, _) in PARENTS.items():
            date = "upload_date" if kind == "video" else "published_at"
            rows = con.execute(f"SELECT * FROM {table} WHERE target_id IN (?,?) ORDER BY {date}, {key}",
                               ALLOWED_GROUPS)
            if kind == "video":
                rows = rows.fetchall()
            for row in rows:
                group, ident = row["target_id"], row[key]
                gdir = dl_root / GROUP_PLATFORMS[group] / group
                stamp = row[date] or ""
                if kind == "video":
                    if group not in by_group:
                        videos = (dict(r) for r in rows if r["target_id"] == group)
                        by_group[group] = archive_video_files(gdir, videos, buffer)
                    matched = by_group[group][ident]
                else:
                    stamp = stamp[:10]
                    folder = (row["folder_relpath"] or "").replace("\\", "/").lstrip("/")
                    directory = gdir / folder
                    if not folder or not directory.is_dir():
                        pattern = f"*{ident}" if kind == "dynamic" else f"*cv{ident}*"
                        directory = next((gdir / table).glob(pattern), None)
                    paths = sorted(directory.rglob("*")) if directory and directory.is_dir() else ()
                    matched = [p for p in paths if p.is_file() and p.suffix.lower() not in EXCLUDED_EXTENSIONS
                               and not p.name.startswith(".")]
                parents[table].append(dict(row=dict(row), group=group, files=matched, date=stamp if len(stamp) == 10 else ""))

    # Profile resources are not owned by video or post directories.
    profile_files = {}
    for group in ALLOWED_GROUPS:
        folder = dl_root / GROUP_PLATFORMS[group] / group / "profile"
        for path in folder.rglob("*") if folder.is_dir() else ():
            if path.is_file() and path.suffix.lower() not in EXCLUDED_EXTENSIONS:
                profile_files["data/archive/" + path.relative_to(dl_root).as_posix()] = path
    comments = []
    # Only reuse the CLI's private, already sanitized snapshot. Published inputs are read-only.
    attached = any(is_comment(path) for entries in parents.values()
                   for item in entries for path in item["files"])
    # Bootstrap reads the full restore in place, including standalone comments/ files.
    reuse = preserve_published_files or (sanitized_snapshot and not attached and tmp_dir in dl_root.parents)
    frozen_root = dl_root if reuse else tmp_dir / "archive_files/data/archive"
    def materialize(paths):
        for path in paths:
            if path in buffer:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(buffer.pop(path))

    if not reuse:
        materialize(list(buffer))
    from entity_index import supplemental_items
    if not reuse:
        profile_files = dict(zip(profile_files, freeze_files(list(profile_files.values()), dl_root, frozen_root,
                                                             preserve_bytes=sanitized_snapshot)))
    with closing(sqlite3.connect(snap_db.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        extras = choose_changes(supplemental_items(connection, profile_files), previous, new_only=new_only)
    if not new_only and not preserve_published_files:
        extras.extend(explicit_removals(raw_db, previous))
    changed_profiles = {i["group"] for i in extras if i["table"] == "profiles"}
    extras = [i for i in extras if i["table"] != "profile_snapshots"
              or preserve_published_files or i["group"] in changed_profiles]
    carrier_files = {}
    for table, (kind, key_col, _) in PARENTS.items():
        for item in parents[table]:
            row, grp = item["row"], item["group"]
            oid = parent_oid(table, row)
            if item["date"]:
                parent_dates[(grp, kind, oid)] = item["date"]
            files = item["files"] if reuse else freeze_files(
                item["files"], dl_root, frozen_root, preserve_bytes=preserve_published_files or sanitized_snapshot)
            cfiles = [f for f in files if is_comment(f)]
            carrier_files[(grp, kind, oid)] = cfiles
            item["files"] = [f for f in files if f not in cfiles]
            # Older deltas may have assigned a different set of files to a video.
            # Keep comment discovery separate and rehash the pinned files from disk.
            if published_records and kind == "video":
                key = entity_key(grp, kind, row[key_col])
                pinned = published_records.get(key, {}).get("files")
                if pinned is not None:
                    item["files"] = published_video_files(frozen_root, grp, pinned)
            item["entity_record"] = entity_record(grp, kind, str(row[key_col]), row,
                item["files"], frozen_root, file_prefix="data/archive/", buffer=buffer, comment_oid=oid)
        parents[table] = choose_changes(parents[table], previous, new_only=new_only)
    if published_db:
        from published import select_parents
        select_parents(parents, previous, published_db)
    for item in parents["videos"]:
        materialize(item["files"])
    generated_only = not attached and not preserve_published_files
    if early and not generated_only:
        raise ValueError("Unexpected attached comments during early detection")
    if not early and generated_only and comment_cache:
        cache = CommentCache(repo_root, previous, snapshot_digest if sanitized_snapshot else None, raw_db)
    repeat = cache and cache.repeat
    if not generated_only or repeat:
        carriers = changed_carriers(parents) if repeat else None
        if not repeat or carriers:
            export_archive_snapshot(raw_db, snap_db, tables=("comments",), carriers=carriers)
    if published_db:
        from incremental import merge_comments
        if generated_only:
            export_archive_snapshot(raw_db, snap_db, tables=("comments",))
        with closing(sqlite3.connect(snap_db)) as db, db:
            changed = merge_comments(db, published_db, previous)
            # New posts also own their empty thread. A missing old thread never means deletion.
            changed.update(key for key in carrier_files
                           if entity_key(key[0], "comments", f"{key[1]}:{key[2]}") not in previous)
    if attached and not preserve_published_files:
        from export_policy import synchronize_comment_files
        # Keep physical paths parallel to their full archive names for this seam.
        file_map = {"data/archive/" + path.relative_to(frozen_root).as_posix(): path
                    for path in frozen_root.rglob("*") if path.is_file()} if frozen_root.exists() else {}
        synchronize_comment_files(snap_db, file_map, staging_root=frozen_root.parents[1])
    mode = "rw" if generated_only and not repeat and not published_db else "ro"
    with closing(sqlite3.connect(snap_db.resolve().as_uri() + "?mode=" + mode, uri=True)) as con, con:
        deferred = False
        if mode == "rw":
            # Validate each thread before cache lookup, commit only after the last one.
            con.execute("BEGIN")
            deferred = sanitized_snapshot and project_comments(con, raw_db)
            if not deferred:
                copy_archive_tables(con, raw_db, ALLOWED_GROUPS, ("comments",))
        if published_db:
            comments = thread_changes(con, sorted(changed), frozen_root, previous, None,
                                      None if generated_only else carrier_files)
        elif not repeat:
            comments = detect_threads(con, carrier_files, frozen_root, previous, cache, generated_only,
                                      raw_db if deferred and pool else None, pool, pending)
        if deferred:
            con.execute("DROP VIEW temp.comments")
            copy_threads(con, changed_carriers(parents, comments))
    if cache:
        cache.save(comments)
    if new_only:
        comments = [item for item in comments if item["operation"] == "add"]
    dates = [item["date"] for entries in parents.values() for item in entries if item["date"]]
    if not dates:
        for item in comments:
            key = item["group"], item["carrier_kind"], item["oid"]
            stamp = item["entity_record"]["comment_stats"].get("date_max") or parent_dates.get(key, "")
            if len(stamp) == 10:
                dates.append(stamp)
    return detected_delta(repo_root, "archive", dates, snapshot_db=snap_db, dl_root=frozen_root,
                          comments=comments, supplemental=extras, merged_threads=bool(published_db), **parents)


@staged_package
def package_archive_delta(delta, *, tag, base_tag, repo, out_dir, max_part_raw_mb, compresslevel):
    from export_policy import insert_sql, public_database

    date_start, date_end = delta["date_start"], delta["date_end"]
    files = {group: {} for group in delta["groups"]}
    for item in delta_items(delta):
        group = item["group"]
        root = delta["dl_root"] / GROUP_PLATFORMS[group] / group
        for path in item["files"]:
            files[group][path.relative_to(root).as_posix()] = path
    for paths in files.values():
        for path in paths.values():
            verify_text_file_sanitized(path)
    buckets = {g: classify_group_files(g, paths, baseline=False) for g, paths in files.items()}
    assets = list(archive_assets(out_dir, buckets, compresslevel, max_part_raw_mb * 1024**2, tag=tag))

    tables = tuple(PARENTS)
    # Parent-only edits must not replace comments or their FTS rows.
    carriers = ({(c["group"], c["carrier_kind"], c["oid"]) for c in delta["comments"]}
                if delta.get("merged_threads") else changed_carriers(delta, delta.get("comments", ())))
    db_counts = {table: len(delta[table]) for table in tables}
    with tempfile.TemporaryDirectory(prefix="wmz_arc_db_") as td:
        suffix = tag.removeprefix("archive-delta-").replace(".", "-")
        delta_db = Path(td) / f"biliyt-{suffix}.db"
        with public_database(delta_db, ALLOWED_GROUPS, optimize=True, delta=True) as db:
            db.row_factory = sqlite3.Row
            for ddl in BILIYT_DDL:
                db.execute(ddl)
            db.execute("INSERT INTO schema_migrations(version, applied_at, description) VALUES (1, ?, ?)",
                       (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        f"Sanitized biliyt archive delta ({date_start} ~ {date_end})"))
            for table in tables:
                columns = public_columns(db, table)
                db.executemany(insert_sql(table, columns, replace=True),
                               ([item["row"].get(c) for c in columns] for item in delta[table]))

            for item in delta.get("supplemental", ()):
                if item.get("operation") == "remove":
                    continue
                table = item["table"]
                columns = public_columns(db, table)
                db.execute(insert_sql(table, columns, replace=True), [item["row"][c] for c in columns])

            # Copy only selected threads in the original order, without materializing comment rows.
            db.execute("ATTACH DATABASE ? AS source", (delta["snapshot_db"].resolve().as_uri() + "?mode=ro",))
            copy_threads(db, carriers)
            counts, summary = comment_catalog(db)
            db_counts["comments"] = sum(counts.values())
            rebuild_archive_fts(db)
            db_counts["search_fts"] = db.execute("SELECT COUNT(*) FROM search_fts").fetchone()[0]

        assets.extend(database_assets(out_dir, "archive", delta_db, compresslevel, tag=tag))

    catalogs = {}
    for table, (kind, _, _) in PARENTS.items():
        rows = defaultdict(list)
        for item in delta[table]:
            group, row = item["group"], item["row"]
            if kind == "video":
                entry = video_row(group, row, counts, any(f.suffix.lower() == ".srt" for f in item["files"]))
            else:
                entry = post_row(group, kind, row, counts)
            rows[group].append(entry)
        catalogs[CATALOG_FIELDS[table]] = dict(rows)

    manifest, change_records = write_delta_manifest("archive", tag, repo, delta, assets, out_dir)
    title = f"[归档 · 增量] {date_start} ~ {date_end}"
    coverage = [
        "- **内容说明**：覆盖本期新增或修订的视频元信息/封面/平台字幕、动态、专栏、精选评论及脱敏增量 SQLite（含 FTS5 索引行）。",
        "",
        "### 覆盖统计",
        "",
        "| 视频 | 动态 | 专栏 | 包内精选评论 | 包内 FTS5 行 |",
        "| ---: | ---: | ---: | ---: | ---: |",
        f"| {db_counts['videos']:,} | {db_counts['dynamics']:,} | {db_counts['articles']:,} | {db_counts['comments']:,} | {db_counts['search_fts']:,} |",
    ]
    write_delta_notes(out_dir, manifest, base_tag, title, coverage)

    return dict(module="archive", change_records=change_records, tag=tag, title=title, out_dir=out_dir,
                manifest=manifest, date_start=date_start, date_end=date_end, db_counts=db_counts,
                cmt_summary=summary, bucket_file_counts={g: {k: len(v) for k, v in m.items()}
                                                        for g, m in buckets.items()}, **catalogs)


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
    """Seed fingerprints from a completed full offline restore matching catalog/releases.json."""
    from archive_common import load_release_index
    from restore import asset_owns_path, check_write_target, load_restore_state, require_main_database
    from entity_index import build_baseline_records
    from export_policy import validate_file_path

    published_root = Path(published_root).resolve()
    state_path = published_root / ".weimingzi-restore.json"
    if not state_path.is_file():
        raise ValueError("Bootstrap requires .weimingzi-restore.json from a full published restore")
    state = load_restore_state(state_path)
    release_path = repo_root / "catalog/releases.json"
    index = load_release_index(release_path)

    def matches_index(records, index, partial=False):
        actual = {r["entity_key"]: r for r in records}
        return ((partial or len(actual) == len(index)) and index.keys() <= actual.keys()
                and all(not record_changed(actual[k], row) for k, row in index.items()))

    to_write = {}
    for stream in wanted:
        entry = index["streams"][stream]
        chain = [entry["base"]] + entry.get("deltas", [])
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
                # Only the latest v1 boundary is known for entities absent from subsequent changes.
                expected.clear()
                legacy = tag
                continue
            for key, row in bootstrap_changes(folder, manifest["changes"]).items():
                if row.get("operation") == "remove":
                    expected.pop(key, None)
                else:
                    expected[key] = dict(row, last_release_tag=tag)
        head = chain[-1]["tag"]
        if stream == "archive" or legacy:
            with tempfile.TemporaryDirectory(prefix="wmz_bootstrap_") as td:
                scratch = Path(td)
                (scratch / "catalog").mkdir()
                shutil.copy2(release_path, scratch / "catalog/releases.json")
                detect = detect_archive_delta if stream == "archive" else detect_asr_delta
                options = dict(downloads_root=published_root / "data/archive",
                               published_records=expected) if stream == "archive" else {}
                result = detect(published_root, scratch, scratch, source_db=db, preserve_published_files=True, **options)
                records = [dict(item["entity_record"], last_release_tag=legacy or head) for item in delta_items(result or {})]
        else:
            # Rebuild all published rows, including incomplete transcripts excluded by delta detection.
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
        # Old archive manifests did not index account/favorite rows. Bind these
        # to the restored baseline without weakening checks on existing entities.
        if stream == "archive":
            extras = {kind for kind, _ in SUPPLEMENTAL.values()}
            for r in records:
                key = r["entity_key"]
                if r["entity_type"] in extras and key not in expected:
                    expected[key] = dict(r, last_release_tag=chain[0]["tag"])
        if not matches_index(records, expected, partial=legacy is not None):
            if stream == "archive":
                actual = {r["entity_key"]: r for r in records}
                for key, pinned in expected.items():
                    if key not in actual:
                        raise ValueError(f"Bootstrap archive content differs: missing entity {key}")
                    for name, digest in pinned.get("files", {}).items():
                        if actual[key]["files"].get(name) != digest:
                            raise ValueError(f"Bootstrap archive content differs: file mismatch {name}")
                    if record_changed(actual[key], pinned):
                        raise ValueError(f"Bootstrap archive content differs: entity mismatch {key}")
            raise ValueError(f"Bootstrap {stream} content differs from published fingerprints")
        for record in records:
            if record["entity_key"] in expected:
                record["last_release_tag"] = expected[record["entity_key"]]["last_release_tag"]
        target = repo_root / "catalog" / f"items_{stream}.jsonl"
        if item_index_initialized(target):
            existing = load_item_index(target)
            if stream == "archive":
                if not matches_index(records, existing, partial=True):
                    raise ValueError("Archive index differs from verified restore")
                for record in records:
                    if old := existing.get(record["entity_key"]):
                        record["last_release_tag"] = old["last_release_tag"]
                if {r["entity_key"]: r for r in records} != existing:
                    to_write[stream] = target, records, head
                continue
            if stream != "polished" or all(record.get("polished_row") for record in existing.values()):
                continue
            if not matches_index(records, existing):
                raise ValueError("Legacy polished index differs from the verified published restore")
            # Enrich legacy rows only; retain all published v1 fingerprints and
            # per-entity last_release_tag rather than resetting publication state.
            records = [dict(existing[r["entity_key"]], polished_row=r["polished_row"]) for r in records]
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


def prepare_delta_inputs(asr_root: Path, archive_root: Path, wanted: set[str], dest: Path, on_backup=None, *, parallel=False, on_ready=None):
    from export_policy import ALLOWED_EXTENSIONS
    sources = {"asr": asr_root / "data/pipeline.db", "archive": archive_root / "state/biliyt.db"}
    databases = {key: path for key, path in sources.items() if key in wanted and path.is_file()}

    def archive_files(folder, prefix):
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                key = prefix + "/" + entry.name
                if entry.is_dir(follow_symlinks=False):
                    yield from archive_files(entry.path, key)
                elif os.path.splitext(entry.name)[1].lower() in ALLOWED_EXTENSIONS and entry.is_file():
                    yield key, Path(entry.path)

    def discover():
        files = {}
        if "archive" in databases:
            for group in ALLOWED_GROUPS:
                folder = f"downloads/{GROUP_PLATFORMS[group]}/{group}"
                root = archive_root / folder
                if root.is_dir():
                    files.update(archive_files(root, "archive/" + folder))
        return files

    buffer = {}
    snapshot = create_snapshot(databases, discover, dest, buffer=buffer, on_backup=on_backup,
                               overlap_db="archive" if parallel else None, on_ready=on_ready)
    metadata = snapshot.public_metadata(content_digest)
    return snapshot.databases, dest / "files/archive", metadata, buffer


def input_counts(database, stream):
    if not database or not database.is_file():
        return 0, 0
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if stream == "archive":
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            return sum(db.execute(f"SELECT count(*) FROM {table} WHERE target_id IN (?,?)",
                                  ALLOWED_GROUPS).fetchone()[0]
                       for table in (*PARENTS, *SUPPLEMENTAL, "comments") if table in tables), 0
        table, field, done = (("videos", "status", "completed") if stream == "polished"
                              else ("media_items", "asr_status", "done"))
        return db.execute(f"SELECT count(*),count(*) FILTER (WHERE {field} IS NOT ?) FROM {table} "
                          "WHERE source_group IN (?,?)", (done, *ALLOWED_GROUPS)).fetchone()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Automatically detect, package, and publish immutable time-range delta releases."
    )
    parser.add_argument("--module", "--modules", dest="modules", nargs="+", default=["all"],
                        choices=("all", *KNOWN_MODULES),
                        help="Streams to check/package (default: all = asr archive polished).")
    for flag, default, label in (
        ("--asr-root", DEFAULT_ASR_ROOT, "Upstream qwen3-asr-pipeline"),
        ("--biliyt-root", DEFAULT_BILIYT_ROOT, "Upstream biliyt-archiver"),
        ("--polish-root", Path("/opt/asr-polish"), "Upstream polished workspace"),
        ("--repo-root", REPO_ROOT, "Local weimingzi_archive clone"),
    ):
        parser.add_argument(flag, type=Path, default=default, help=f"{label} root (default: {default}).")
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repository slug (default: {DEFAULT_REPO}).")
    parser.add_argument("--dist-root", type=Path, help="Staging directory for .tar.gz assets (default: <repo-root>/release_dist).")
    parser.add_argument("--max-part-raw-mb", type=int, default=DEFAULT_MAX_PART_RAW_MB,
                        help=f"Split archive parts above this raw MB (default: {DEFAULT_MAX_PART_RAW_MB}).")
    parser.add_argument("--level", type=int, default=6, choices=range(1, 10))
    parser.add_argument("--wait-lock-sec", type=int, default=600,
                        help="Max seconds to wait for upstream biliyt/asr locks (default: 600).")
    parser.add_argument("--parallel", action="store_true",
                        help="Overlap independent streams during detection, packaging and offline verification.")
    parser.add_argument("--comment-cache", action="store_true",
                        help="Reuse verified unchanged SQL comment digests under <repo-root>/.state.")
    parser.add_argument("--published-cache", type=Path,
                        help="Merge existing archive comments and compare content with the verified release chain. Cache database assets here.")
    parser.add_argument("--new-only", action="store_true", help="Skip updates to existing ASR and Archive entities.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview changes without publishing or changing repository metadata; temporary snapshots are created.")
    parser.add_argument("--publish", action="store_true",
                        help="Publish verified assets, then update, commit and push metadata.")
    parser.add_argument("--skip-git-pull", action="store_true", help="Skip initial git pull --ff-only origin main.")
    parser.add_argument("--keep-dist", action="store_true", help="Keep staging artifacts after publishing.")
    parser.add_argument("--bootstrap-from", type=Path, metavar="PUBLISHED_RESTORE_ROOT",
        help="Initialize entity indexes from a completed full offline restore matching catalog/releases.json; writes only catalog/items_*.jsonl.")
    parser.add_argument("--allow-uninitialized-index", action="store_true",
        help="Explicitly replay all currently available entities when published fingerprint indexes are not initialized; never assumes live upstream was published.")
    args = parser.parse_args()
    if args.dry_run and (args.publish or args.bootstrap_from):
        parser.error("--dry-run cannot be combined with --publish or --bootstrap-from")
    if args.published_cache and (args.bootstrap_from or args.comment_cache or args.new_only):
        parser.error("--published-cache cannot be used with bootstrap, comment-cache or new-only")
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
        uninitialized = [stream for stream in sorted(wanted) if not item_index_initialized(repo_root / "catalog" / f"items_{stream}.jsonl")
                         and (stream != "polished" or (args.polish_root / ".data/state.db").is_file())]
        if uninitialized:
            log("Fingerprint indexes uninitialized: " + ", ".join(uninitialized) + "; first run would replay all available content.")
            if not args.dry_run and not args.allow_uninitialized_index:
                raise ValueError("Initialize fingerprints from published offline assets or explicitly pass --allow-uninitialized-index to replay available content.")

        if not args.dry_run:
            wait_for_upstream_locks(
                [
                    args.biliyt_root / "state" / ".sync.lock",
                    Path("/opt/biliyt-asr-job/runtime/.job.lock"),
                ],
                timeout_sec=args.wait_lock_sec,
            )

        # Fail before creating packages when the local catalog is malformed.
        json.loads((repo_root / "catalog/stats.json").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory(prefix="wmz_delta_snap_") as snap_td:
            snap_dir = Path(snap_td)
            published_db = None
            if args.published_cache and "archive" in wanted:
                from published import restore_published
                published_db = restore_published(repo_root, args.repo, args.published_cache.resolve(),
                                                 snap_dir / "published")
            from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
            from functools import partial
            parallel = args.parallel and len(wanted) > 1
            workers = min(4, max(2, (os.cpu_count() or 1) - 1))
            with ProcessPoolExecutor(max_workers=workers) if parallel else nullcontext() as pool:
                def schedule(func, *args, **kwargs):
                    return pool.submit(func, *args, **kwargs).result if pool else partial(func, *args, **kwargs)

                polished = (schedule(detect_polished_delta, args.polish_root, repo_root, snap_dir / "polished", parallel=parallel)
                            if "polished" in wanted else None)
                # Start ASR on the closed backup. Staging still waits for every
                # observation to pass, even when the worker finishes first.
                asr = None

                def start_asr(name, db):
                    nonlocal asr
                    if name == "asr":
                        asr = schedule(detect_asr_delta, args.asr_root, repo_root, snap_dir, source_db=db, new_only=args.new_only)

                early = None

                def start_comments(raw, digest, files):
                    nonlocal early
                    early = start_archive(raw, digest, files, repo_root, snap_dir, args.comment_cache, pool)

                databases, frozen_archive, snapshot_meta, buffer = prepare_delta_inputs(
                    args.asr_root, args.biliyt_root, wanted, snap_dir / "inputs", start_asr, parallel=parallel, on_ready=None if published_db else start_comments)
                if "asr" in wanted and not asr:
                    start_asr("asr", None)
                asr_delta = asr() if asr and not parallel else None
                arc_delta = (detect_archive_delta(frozen_archive, repo_root, snap_dir,
                                                  source_db=databases.get("archive"), sanitized_snapshot=True,
                                                  buffer=buffer, new_only=args.new_only, comment_cache=args.comment_cache, pool=pool, early=early,
                                                  snapshot_digest=snapshot_meta["databases"].get("archive", {}).get("sha256"),
                                                  published_db=published_db)
                             if "archive" in wanted else None)
                if asr and parallel:
                    asr_delta = asr()
                pol_delta = polished() if polished else None
            # Count against the same frozen databases used by detection.
            from release_metadata import delta_items
            for stream, change in (("asr", asr_delta), ("archive", arc_delta), ("polished", pol_delta)):
                if stream in wanted:
                    ops = [i.get("operation", "add") for i in delta_items(change or {})]
                    status = "CHANGED" if ops else "UNCHANGED"
                    if stream == "polished":
                        database = snap_dir / "polished/inputs/db/polished_state.db"
                    else:
                        database = databases.get(stream)
                    checked, unfinished = input_counts(database, stream)
                    log(f"[{stream}] {status} checked={checked} unfinished={unfinished} added={ops.count('add')} "
                        f"updated={ops.count('update')} removed={ops.count('remove')} errors=0")
            for delta in (asr_delta, arc_delta):
                if delta is not None:
                    delta["source_snapshot"] = snapshot_meta
            if asr_delta is None and arc_delta is None and pol_delta is None:
                log("No changed ASR, archive or polished entities detected. Nothing to publish.")
                return 0

            streams = {
                "asr": (asr_delta, package_asr_delta),
                "archive": (arc_delta, package_archive_delta),
                "polished": (pol_delta, package_polished_delta),
            }
            remote_tags = list_remote_release_tags(args.repo, repo_root) if args.publish else set()
            tags = {name: pick_unique_delta_tag(name, delta["date_start"], delta["date_end"],
                                                repo_root, remote_tags)
                    for name, (delta, _) in streams.items() if delta}
            if pol_delta:
                log(f"[polished] Detected {len(pol_delta['items'])} added/updated entity(s) -> tag {tags['polished']}")
            if asr_delta:
                log(f"[asr] Detected {len(asr_delta['items'])} new transcript(s) "
                    f"({asr_delta['date_start']} ~ {asr_delta['date_end']}) -> tag {tags['asr']}")
            if arc_delta:
                log(f"[archive] Detected {len(arc_delta['videos'])} video(s), {len(arc_delta['dynamics'])} dynamic(s), "
                    f"{len(arc_delta['articles'])} article(s) "
                    f"({arc_delta['date_start']} ~ {arc_delta['date_end']}) -> tag {tags['archive']}")

            if args.dry_run:
                log("Dry-run complete; temporary snapshots discarded, repository metadata and publication untouched.")
                return 0

            def build(name):
                delta, package = streams[name]
                return package(delta, tag=tags[name], base_tag=delta["dependency"]["base_tag"],
                               repo=args.repo, out_dir=dist_root / tags[name],
                               max_part_raw_mb=args.max_part_raw_mb, compresslevel=args.level)

            def verify(pkg):
                log(f"Staged {pkg['tag']} at {pkg['out_dir']}: {len(pkg['manifest']['assets'])} asset(s), "
                    f"{format_size(pkg['manifest']['total_raw_bytes'])} -> "
                    f"{format_size(pkg['manifest']['total_archive_bytes'])}")
                smoke_verify_release(pkg["out_dir"], repo_root)
                log(f"[OK] Offline restore smoke verification passed for {pkg['tag']}")

            # Preserve manifest order and wait for all workers before cleanup or publication.
            with ThreadPoolExecutor(len(tags)) if parallel and len(tags) > 1 else nullcontext() as workers:
                run = workers.map if workers else map
                packages = list(run(build, tags))
                list(run(verify, packages))
                built = dict(zip(tags, packages))

        if not args.publish:
            log("Package-only mode complete (pass --publish to commit, push, and publish Releases).")
            return 0

        publish_packages(packages, repo_root, args.repo,
                         lambda root: update_repo_metadata(root, built.get("asr"), built.get("archive"),
                                                           built.get("polished")),
                         keep_dist=args.keep_dist, session=journal)
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"FAILED errors=1: {exc}", file=sys.stderr)
        raise SystemExit(1)
