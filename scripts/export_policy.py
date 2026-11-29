"""Public export contract. Unknown SQL columns/tables never cross this seam."""
from __future__ import annotations

from contextlib import closing
import ipaddress
import json
import re
import sqlite3
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

POLICY_VERSION = 1
ALLOWED_GROUPS = ("bili_23191782", "yt_wujixuanshi")
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
ALLOWED_EXTENSIONS = IMAGE_EXTENSIONS | {".json", ".md", ".txt", ".srt", ".vtt"}
PRIVATE_KEYS = frozenset({"cookie", "cookies", "sessdata", "bili_jct", "authorization", "password", "passwd", "token", "access_token", "refresh_token", "api_key", "apikey", "secret", "username", "user_name", "server_url", "asr_server_url", "endpoint", "proxy", "video_path", "audio_path", "local_path", "download_path", "output_dir", "config_json", "params_json"})
_DRIVE = re.compile(r"(?i)(?:(?<![a-z0-9])[a-z]:[\\/]|(?<!\w)\\\\[a-z0-9][a-z0-9._-]{0,62}\\[^\s\\/'\"<>|*?:]+)")
_UNIX = re.compile(r"(?:^|[\s\"'])(?:/home/|/Users/|/root/|/tmp/|/private/|/mnt/)")
_SECRET = re.compile(r"(?i)(?:SESSDATA|bili_jct|authorization\s*[:=]|(?:access_token|api_key|password)\s*[:=]|modal\.run)")
_URL = re.compile(r"https?://[^\s<>\"']+")


def validate_file_path(relative: str) -> str:
    value = relative.replace("\\", "/")
    p = PurePosixPath(value)
    if p.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")) or ":" in value:
        raise ValueError(f"Unsafe export path: {relative!r}")
    if p.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported export file type: {relative!r}")
    if any(part.startswith(".") for part in p.parts) or p.name.lower() in {"cookies.txt", "config.json", "credentials.json"}:
        raise ValueError(f"Private export file: {relative!r}")
    assert_public(value, "file path")
    return value


def _private_url(value: str) -> bool:
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    if not host.isascii() and "." not in host:
        return False
    if host == "localhost" or host.endswith((".local", ".internal", ".run")) or "." not in host:
        return True
    try:
        addr = ipaddress.ip_address(host)
        return not addr.is_global
    except ValueError:
        return False


def assert_public(value, location: str = "output") -> None:
    """Scan every string recursively; diagnostics never echo rejected values."""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in PRIVATE_KEYS:
                raise ValueError(f"Sensitive field at {location}.{key}")
            assert_public(str(key), location + ".key")
            assert_public(item, f"{location}.{key}")
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            assert_public(item, f"{location}[{i}]")
    elif isinstance(value, str):
        if _DRIVE.search(value) or _UNIX.search(value) or _SECRET.search(value):
            raise ValueError(f"Sensitive string at {location}")
        for url in _URL.findall(value):
            if _private_url(url):
                raise ValueError(f"Private URL at {location}")


def sanitize_value(value, location: str = "output"):
    if isinstance(value, dict):
        result = {k: sanitize_value(v, f"{location}.{k}") for k, v in value.items()
                  if str(k).lower() not in PRIVATE_KEYS and not str(k).lower().endswith(("_token", "_secret", "_password"))}
    elif isinstance(value, (list, tuple)):
        result = [sanitize_value(v, f"{location}[{i}]") for i, v in enumerate(value)]
    else:
        result = value
    assert_public(result, location)
    return result


def sanitize_file(src: Path, dest: Path) -> None:
    validate_file_path(dest.name)
    if src.is_symlink():
        raise ValueError("Symlinks are excluded from exports")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() in IMAGE_EXTENSIONS:
        dest.write_bytes(src.read_bytes())
    elif src.suffix.lower() == ".json":
        from package_delta import stable_content
        value = stable_content(sanitize_value(json.loads(src.read_text(encoding="utf-8")), "JSON file"))
        dest.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    else:
        text = src.read_text(encoding="utf-8")
        assert_public(text, "text file")
        dest.write_text(text, encoding="utf-8")


def sanitize_database(conn: sqlite3.Connection) -> None:
    """Clean JSON columns, then scan *all* exported tables and text columns."""
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        if table.startswith("search_fts_"):
            continue
        escaped = table.replace('"', '""')
        cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{escaped}")')]
        for col in cols:
            if col.endswith("_json"):
                quoted = col.replace('"', '""')
                rows = conn.execute(f'SELECT rowid,"{quoted}" FROM "{escaped}" WHERE "{quoted}" IS NOT NULL').fetchall()
                for rowid, val in rows:
                    clean = sanitize_value(json.loads(val), f"{table}.{col}")
                    conn.execute(f'UPDATE "{escaped}" SET "{quoted}"=? WHERE rowid=?', (json.dumps(clean, ensure_ascii=False, sort_keys=True), rowid))
        for row in conn.execute(f'SELECT * FROM "{escaped}"'):
            for col, val in zip(cols, row):
                if col.endswith("_json") and val is not None:
                    continue
                assert_public(val, f"{table}.{col}")


# Logical schema v1 must retain the column shape of the published ASR base.
# Operational diagnostics stay nullable and are cleared below, never copied as
# arbitrary upstream strings. Unknown future columns remain excluded.
ASR_COLUMNS = {
    "id": "INTEGER PRIMARY KEY", "source_group": "TEXT", "video_id": "TEXT", "title": "TEXT",
    "video_rel_path": "TEXT", "video_path": "TEXT", "audio_path": "TEXT", "duration_sec": "REAL",
    "txt_path": "TEXT", "srt_path": "TEXT", "json_path": "TEXT", "asr_status": "TEXT",
    "asr_started_at": "TEXT", "asr_finished_at": "TEXT", "asr_server_url": "TEXT",
    "created_at": "TEXT", "updated_at": "TEXT", "audio_status": "TEXT", "audio_finished_at": "TEXT",
    "asr_attempts": "INTEGER", "asr_error": "TEXT", "asr_message": "TEXT", "asr_mode": "TEXT",
    "asr_progress": "REAL", "asr_task_id": "TEXT", "asr_updated_at": "TEXT",
    "audio_error": "TEXT", "audio_format": "TEXT", "audio_preset": "TEXT",
    "audio_size_bytes": "INTEGER", "audio_started_at": "TEXT", "video_mtime": "REAL",
    "video_size_bytes": "INTEGER",
}


def export_asr_db(src: Path, dest: Path, transcripts_dir: Path, groups) -> dict:
    if not groups or not set(groups).issubset(ALLOWED_GROUPS):
        raise ValueError("Invalid creator whitelist")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    source = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)
    target = sqlite3.connect(dest)
    try:
        cols = list(ASR_COLUMNS)
        target.execute("CREATE TABLE media_items (" + ",".join(f'"{c}" {ASR_COLUMNS[c]}' for c in cols) + ", UNIQUE(source_group,video_id))")
        target.execute("CREATE TABLE pipeline_runs (id INTEGER PRIMARY KEY, source_group TEXT, started_at TEXT, finished_at TEXT, config_json TEXT, params_json TEXT)")
        available = {r[1] for r in source.execute("PRAGMA table_info(media_items)")}
        if not {"source_group", "video_id"}.issubset(available):
            raise ValueError("ASR input lacks entity keys")
        selected = [c for c in cols if c in available]
        sql = ','.join(f'"{c}"' for c in selected)
        placeholders = ','.join('?' for _ in groups)
        for values in source.execute(f'SELECT {sql} FROM media_items WHERE source_group IN ({placeholders})', list(groups)):
            row = dict(zip(selected, values))
            grp = row["source_group"]
            for col in ("video_rel_path", "video_path"):
                raw = row.get(col) or row.get("video_rel_path") or ""
                name = Path(str(raw).replace(chr(92), '/')).name if raw else ""
                row[col] = (name if col == "video_rel_path" else f"videos/{grp}/{name}") if name else None
            for column in ("audio_path", "asr_server_url", "asr_error", "asr_message", "asr_task_id", "audio_error"):
                row[column] = None
            for col in ("txt_path", "srt_path", "json_path"):
                raw = row.get(col)
                name = Path(str(raw).replace(chr(92), '/')).name if raw else ""
                row[col] = f"data/transcripts/{grp}/{name}" if name and (transcripts_dir / grp / name).is_file() else None
            target.execute('INSERT INTO media_items (' + ','.join(f'"{c}"' for c in row) + ') VALUES (' + ','.join('?' for _ in row) + ')', list(row.values()))
        sanitize_database(target)
        target.commit()
        target.execute("VACUUM")
        upstream_tables = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {"excluded_columns": sorted(available - set(cols)),
                "excluded_tables": sorted(upstream_tables - {"media_items", "pipeline_runs", "sqlite_sequence"}),
                "policy_version": POLICY_VERSION}
    finally:
        target.close()
        source.close()


POLISHED_COLUMNS = {
    "id": "INTEGER PRIMARY KEY",
    "source_group": "TEXT NOT NULL",
    "video_id": "TEXT NOT NULL",
    "upload_date": "TEXT",
    "title": "TEXT NOT NULL",
    "source_url": "TEXT",
    "duration_sec": "REAL",
    "source_txt_path": "TEXT",
    "polished_md_path": "TEXT NOT NULL",
    "flow_id": "TEXT NOT NULL",
    "status": "TEXT NOT NULL",
    "model_id": "TEXT",
    "input_chars": "INTEGER NOT NULL",
    "output_chars": "INTEGER NOT NULL",
    "output_bytes": "INTEGER NOT NULL",
    "output_sha256": "TEXT NOT NULL",
    "total_chunks": "INTEGER NOT NULL",
    "completed_chunks": "INTEGER NOT NULL",
    "audit_status": "TEXT",
    "audit_findings": "INTEGER NOT NULL",
    "audit_high": "INTEGER NOT NULL",
    "audit_medium": "INTEGER NOT NULL",
    "audit_low": "INTEGER NOT NULL",
    "revision_status": "TEXT",
    "revision_applied": "INTEGER NOT NULL",
    "revision_skipped": "INTEGER NOT NULL",
    "revision_failed": "INTEGER NOT NULL",
    "updated_at": "TEXT",
}


def export_polished_db(rows: list[dict], dest: Path, groups) -> dict:
    """Create a lightweight sanitized polished.db from validated public row dicts."""
    if not groups or not set(groups).issubset(ALLOWED_GROUPS):
        raise ValueError("Invalid creator whitelist")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    cols = list(POLISHED_COLUMNS)
    insert_cols = [c for c in cols if c != "id"]
    target = sqlite3.connect(dest)
    try:
        col_defs = ", ".join(f'"{k}" {v}' for k, v in POLISHED_COLUMNS.items())
        target.execute(
            f'CREATE TABLE polished_documents ({col_defs}, UNIQUE("source_group", "video_id"))'
        )
        target.execute(
            'CREATE INDEX idx_polished_group_status ON polished_documents("source_group", "status")'
        )
        target.execute(
            'CREATE INDEX idx_polished_upload_date ON polished_documents("upload_date")'
        )
        target.execute(
            'CREATE INDEX idx_polished_md_path ON polished_documents("polished_md_path")'
        )
        placeholders = ",".join("?" for _ in insert_cols)
        quoted_cols = ",".join(f'"{c}"' for c in insert_cols)
        allowed = set(groups)
        for item in rows:
            grp = item.get("source_group")
            if grp not in allowed:
                raise ValueError(f"Unexpected creator group in polished export: {grp!r}")
            md_path = str(item.get("polished_md_path") or "")
            if not md_path.startswith(f"data/polished/{grp}/") or not md_path.endswith(".md"):
                raise ValueError(f"Invalid polished_md_path: {md_path!r}")
            validate_file_path(md_path)
            src_txt = item.get("source_txt_path")
            if src_txt:
                if not str(src_txt).startswith(f"data/transcripts/{grp}/"):
                    raise ValueError(f"Invalid source_txt_path: {src_txt!r}")
                validate_file_path(str(src_txt))
            values = [item.get(c) for c in insert_cols]
            target.execute(
                f"INSERT INTO polished_documents ({quoted_cols}) VALUES ({placeholders})",
                values,
            )
        sanitize_database(target)
        target.commit()
        target.execute("VACUUM")
        return {
            "exported_rows": len(rows),
            "policy_version": POLICY_VERSION,
        }
    finally:
        target.close()


def build_baseline_records(stream: str, db: Path, files: dict[str, Path], tag: str) -> list[dict]:
    """Build the same entity digest records used by incremental publication."""
    from package_delta import entity_record
    from archive_common import sha256_file
    records = []
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        def record(group, kind, key, content, arcs, **extra):
            # All frozen files share a root; entity_record hashes those bytes.
            paths = [files[a] for a in sorted(set(arcs)) if a in files]
            root = next(iter(files.values())).parents[len(next(iter(files)).split('/')) - 1] if files else db.parent
            item = entity_record(group, kind, str(key), content, paths, root, last_release_tag=tag, **extra)
            # Use the externally declared archive path even for caller-specific layouts.
            item["files"] = {a: sha256_file(files[a]) for a in sorted(set(arcs)) if a in files}
            item["file_sizes"] = {a: files[a].stat().st_size for a in item["files"]}
            records.append(item)
        if stream == "asr":
            for r in conn.execute("SELECT * FROM media_items WHERE source_group IN (?,?)", ALLOWED_GROUPS):
                row = dict(r)
                record(row["source_group"], "asr", row["video_id"], {k: row[k] for k in ("video_id", "title", "duration_sec", "asr_status")}, [row[k] for k in ("txt_path", "srt_path", "json_path") if row[k]], duration_sec=row["duration_sec"] or 0)
        elif stream == "polished":
            for r in conn.execute("SELECT * FROM polished_documents WHERE source_group IN (?,?)", ALLOWED_GROUPS):
                row = dict(r)
                content = {
                    k: row[k]
                    for k in (
                        "video_id",
                        "upload_date",
                        "title",
                        "flow_id",
                        "status",
                        "model_id",
                        "input_chars",
                        "output_chars",
                        "audit_status",
                        "audit_findings",
                        "revision_status",
                        "revision_applied",
                    )
                }
                arcs = [row["polished_md_path"]] if row.get("polished_md_path") else []
                record(
                    row["source_group"],
                    "polished",
                    row["video_id"],
                    content,
                    arcs,
                    status=row["status"],
                    output_chars=row["output_chars"],
                )
        else:
            carriers = {}
            for table, kind, key in (("videos", "video", "video_id"), ("dynamics", "dynamic", "dynamic_id"), ("articles", "article", "cv_id")):
                for r in conn.execute(f'SELECT * FROM "{table}" WHERE target_id IN (?,?)', ALLOWED_GROUPS):
                    row = dict(r)
                    group = row["target_id"]
                    platform = "bilibili" if group.startswith("bili_") else "youtube"
                    prefix = f"data/archive/{platform}/{group}/"
                    if table == "videos":
                        info = row.get("info_json_relpath") or ""
                        stem = info[:-10] if info.endswith(".info.json") else ""
                        selected = [a for a in files if a.startswith(prefix) and ((stem and a[len(prefix):].startswith(stem + '.')) or f'[{row[key]}]' in Path(a).name or a[len(prefix):] in [row.get(c) for c in ("info_json_relpath", "subtitle_relpath", "thumbnail_relpath")])]
                    else:
                        folder = (row.get("folder_relpath") or "").rstrip('/')
                        selected = [a for a in files if folder and a.startswith(prefix + folder + '/')]
                    cfiles = [a for a in selected if '.comments.' in a or Path(a).name in {"comments.json", "comments.md"}]
                    oid = str(row.get("aid") or row[key]) if kind == "video" else str(row.get("comment_oid") or row[key])
                    carriers[(group, kind, oid)] = cfiles
                    record(group, kind, row[key], row, [a for a in selected if a not in cfiles], comment_oid=oid)
            carriers.update({(r[0], r[1], str(r[2])): carriers.get((r[0], r[1], str(r[2])), []) for r in conn.execute("SELECT DISTINCT target_id,carrier_kind,oid FROM comments WHERE target_id IN (?,?)", ALLOWED_GROUPS)})
            for (group, kind, oid), arcs in sorted(carriers.items()):
                rows = [dict(r) for r in conn.execute("SELECT * FROM comments WHERE target_id=? AND carrier_kind=? AND oid=? ORDER BY rpid", (group, kind, oid))]
                platform = "bilibili" if group.startswith("bili_") else "youtube"
                generated = f"data/archive/{platform}/{group}/comments/{kind}-{oid}.comments."
                arcs = list(arcs) + [a for a in files if a.startswith(generated)]
                record(group, "comments", f"{kind}:{oid}", rows, arcs, carrier_kind=kind, oid=oid, comment_stats={"comments": len(rows), "carriers": int(bool(rows)), "pinned": sum(int(r.get("is_pinned") or 0) for r in rows), "up_comments": sum(int(r.get("is_up") or 0) for r in rows), "date_max": max((str(r.get("published_at") or "")[:10] for r in rows), default="")})
    return records


def synchronize_comment_files(db: Path, files: dict[str, Path], staging_root: Path | None = None) -> None:
    """Render carrier files from exported SQL, including emptied carriers.

    This mutates only frozen staging files and the supplied archive-path map.
    """
    records = build_baseline_records("archive", db, files, "")
    first_arc = next(iter(files), None)
    root = staging_root or (files[first_arc].parents[len(first_arc.split('/')) - 1] if first_arc else db.parent / "files")
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        for record in records:
            if record["entity_type"] != "comments":
                continue
            group, kind, oid = record["group"], record["carrier_kind"], record["oid"]
            rows = [sanitize_value({k: v for k, v in dict(r).items() if k != "id"}) for r in conn.execute(
                "SELECT * FROM comments WHERE target_id=? AND carrier_kind=? AND oid=? ORDER BY rpid", (group, kind, oid))]
            paths = list(record["files"])
            if not paths:
                platform = "bilibili" if group.startswith("bili_") else "youtube"
                base = f"data/archive/{platform}/{group}/comments/{kind}-{oid}.comments"
                paths = [base + ".json", base + ".md"]
            for arc in paths:
                validate_file_path(arc)
                target = files.get(arc, root / arc)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.suffix.lower() == ".json":
                    from package_delta import stable_content
                    target.write_text(json.dumps(stable_content(rows), ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
                elif target.suffix.lower() == ".md":
                    text = "\n\n".join(str(r.get("author_name") or "") + ": " + str(r.get("content") or "") for r in rows) + "\n"
                    assert_public(text, "comment markdown")
                    target.write_text(text, encoding="utf-8")
                files[arc] = target


def promote_baseline_metadata(out_dir: Path, shadow_repo_root: Path, stream: str, manifest: dict) -> None:
    """Promote only this stream's staged state, merging the current other stream."""
    import shutil
    from archive_common import atomic_write_json, update_release_index
    context_path = out_dir / "PACKAGE_CONTEXT.json"
    if not context_path.is_file():
        raise ValueError("Missing baseline package context; repackage before publishing")
    context = json.loads(context_path.read_text(encoding="utf-8"))
    index_path = shadow_repo_root / "catalog" / "releases.json"
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {"streams": {}}
    if index.get("streams", {}).get(stream) != context.get("expected_stream"):
        raise ValueError("This release stream changed after packaging; prepare a new baseline")
    staged = out_dir / "metadata"
    if not staged.is_dir():
        raise FileNotFoundError("Missing staged metadata; repackage before publishing")
    for source in staged.rglob("*"):
        relative = source.relative_to(staged)
        if source.is_file() and relative.as_posix() not in {"catalog/releases.json", "catalog/stats.json"}:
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
        current.setdefault("latest_tags", {})[stream] = manifest["tag"]
        current.setdefault("delta_tags", {})[stream] = []
        current["updated_at_utc"] = prepared["updated_at_utc"]
        current.setdefault("creator", prepared.get("creator", {}))
        assert_public(current, "promoted stats")
        atomic_write_json(stats_path, current)
    update_release_index(shadow_repo_root, manifest, out_dir / "MANIFEST.json")
    if all(current.get("modules", {}).get(key, {}).get("latest_tag") for key in ("asr", "archive")):
        from package_delta import update_readme_snapshot_section
        update_readme_snapshot_section(shadow_repo_root, current)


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


def capture_baseline_context(out_dir: Path, repo_root: Path, stream: str) -> None:
    from archive_common import atomic_write_json
    from publish_state import assert_staging_available
    assert_staging_available(repo_root, out_dir)
    path = repo_root / "catalog" / "releases.json"
    index = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"streams": {}}
    atomic_write_json(out_dir / "PACKAGE_CONTEXT.json", {"stream": stream, "expected_stream": index.get("streams", {}).get(stream)})
