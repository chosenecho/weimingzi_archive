"""Public export contract. Unknown SQL columns/tables never cross this seam."""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from archive_common import ALLOWED_GROUPS, IMAGE_EXTENSIONS, PRIVATE_KEYS, checked_schema
from entity_index import archive_carriers, comment_stem

POLICY_VERSION = 1
ALLOWED_EXTENSIONS = IMAGE_EXTENSIONS | {".json", ".md", ".txt", ".srt", ".vtt"}
_DRIVE = re.compile(r"(?i)(?:(?<![a-z0-9])[a-z]:[\\/]|(?<!\w)\\\\[a-z0-9][a-z0-9._-]{0,62}\\[^\s\\/'\"<>|*?:]+)")
_UNIX = re.compile(r"(?:^|[\s\"'])(?:/home/|/Users/|/root/|/tmp/|/private/|/mnt/|/opt/)")
_SECRET = re.compile(r"(?i)(?:SESSDATA|bili_jct|authorization\s*[:=]|(?:access_token|api_key|password)\s*[:=]|modal\.run)")
_URL = re.compile(r"(?i:https?)://[^\s<>\"']+")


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


def archive_inventory(root: Path):
    """Yield public relative names and sources for one creator directory."""
    for folder, _, names in os.walk(root):
        for name in names:
            if (name.startswith(".") or name.lower() == "cookies.txt"
                    or os.path.splitext(name)[1].lower() not in ALLOWED_EXTENSIONS):
                continue
            path = Path(folder) / name
            relative = validate_file_path(path.relative_to(root).as_posix())
            if path.is_symlink():
                raise ValueError(f"Symlink export input: {relative}")
            yield relative, path


def _private_url(value: str) -> bool:
    # Old platform previews truncate the host itself. Match the entire
    # fragment, never a hostname with credentials, a port, or a path.
    if re.fullmatch(r"https?://[a-z]{1,3}[.]{3}", value, flags=re.ASCII | re.IGNORECASE):
        return False
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or ":" in host or host.endswith((".localhost", ".local", ".internal", ".run")):
        return True
    if "." not in host:
        # Keep prose placeholders such as a Chinese host and port description.
        try:
            _ = parsed.port
        except ValueError:
            return False
        return host.isascii()
    try:
        return not ipaddress.ip_address(host).is_global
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
        if "://" in value and any(map(_private_url, _URL.findall(value))):
            raise ValueError(f"Private URL at {location}")


def sanitize_value(value, location: str = "output"):
    def cleaned(item):
        if isinstance(item, dict):
            return {key: cleaned(v) for key, v in item.items()
                    if str(key).lower() not in PRIVATE_KEYS
                    and not str(key).lower().endswith(("_token", "_secret", "_password"))}
        if isinstance(item, (list, tuple)):
            return [cleaned(v) for v in item]
        return item

    result = cleaned(value)
    assert_public(result, location)
    return result


def text_bytes(text: str) -> bytes:
    """Match Path.write_text with the native newline convention."""
    return text.replace("\n", os.linesep).encode("utf-8")


def _export_json(value):
    """Drop operational metadata without treating content objects as counters."""
    from entity_index import NOISE_FIELDS
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            embedded = json.loads(value)
        except ValueError:
            return value
        # Embedded objects also need credential filtering. Keep prose as text.
        cleaned = _export_json(sanitize_value(embedded, "embedded JSON"))
        return value if cleaned == embedded else json.dumps(cleaned, ensure_ascii=False, sort_keys=True)
    if isinstance(value, list):
        return [_export_json(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key.endswith(("_relpath", "_path")):
                continue
            if key in NOISE_FIELDS:
                if key not in {"view", "danmaku", "reply", "play", "like", "share", "favorite", "coin"}:
                    continue
                if not isinstance(item, (dict, list)) and not (isinstance(item, str) and not item.isdecimal()):
                    continue
            result[key] = _export_json(item)
        return result
    return value


def sanitized_bytes(src: Path, raw: bytes | None = None) -> bytes:
    if src.is_symlink():
        raise ValueError("Symlinks are excluded from exports")
    if raw is None:
        raw = src.read_bytes()
    if src.suffix.lower() in IMAGE_EXTENSIONS:
        return raw
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    if src.suffix.lower() == ".json":
        value = _export_json(sanitize_value(json.loads(text), "JSON file"))
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    else:
        assert_public(text, "text file")
    return text_bytes(text)


def sanitize_file(src: Path, dest: Path) -> None:
    validate_file_path(dest.name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(sanitized_bytes(src))


def validate_text_rows(table, columns, rows, checked, *, delta=False):
    # JSON columns are cleaned separately. Text may also occur in numeric columns.
    # Only plain values enter the cache so every batch reports possible embedded JSON.
    structured = False
    locations = [None if col.endswith("_json") else f"{table}.{col}" for col in columns]
    for row in rows:
        for location, val in zip(locations, row):
            if isinstance(val, str) and val not in checked:
                if location:
                    assert_public(val, location)
                    if val.lstrip().startswith(("{", "[")):
                        structured = True
                    elif len(val) <= 128 and len(checked) < 2048:
                        checked.add(val)
                if delta and _FORBIDDEN.search(val):
                    raise RuntimeError(f"Sanitization check FAILED in {table}")
    return structured


def sanitize_database(conn: sqlite3.Connection, groups=ALLOWED_GROUPS, *, delta=False) -> None:
    """Clean JSON columns, then scan *all* exported tables and text columns."""
    for table, cols in checked_schema(conn, groups).items():
        if table.startswith("search_fts_"):
            continue
        escaped = table.replace('"', '""')
        for col in cols:
            if col.endswith("_json"):
                quoted = col.replace('"', '""')
                # Bound peak memory for large video metadata. Finish each SELECT
                # before updating its rows and advance by the immutable rowid.
                last = None
                while True:
                    after = "" if last is None else " AND rowid > ?"
                    rows = conn.execute(
                        f'SELECT rowid,"{quoted}" FROM "{escaped}" WHERE "{quoted}" IS NOT NULL'
                        f'{after} ORDER BY rowid LIMIT 16', () if last is None else (last,)
                    ).fetchall()
                    if not rows:
                        break
                    for rowid, val in rows:
                        clean = sanitize_value(json.loads(val), f"{table}.{col}")
                        text = json.dumps(clean, ensure_ascii=False, sort_keys=True)
                        conn.execute(f'UPDATE "{escaped}" SET "{quoted}"=? WHERE rowid=?', (text, rowid))
                    last = rows[-1][0]
        validate_text_rows(table, cols, conn.execute(f'SELECT * FROM "{escaped}"'), set(), delta=delta)


@contextmanager
def public_database(dest: Path | None, groups, *, optimize=False, delta=False):
    """Publish a fresh database only after schema, rows and sanitization succeed."""
    if not groups or not set(groups).issubset(ALLOWED_GROUPS):
        raise ValueError("Invalid creator whitelist")
    if dest is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) if dest is not None else nullcontext() as td:
        staged = Path(td) / "public.db" if td else ":memory:"
        with closing(sqlite3.connect(staged, uri=True)) as db:
            db.execute("BEGIN")
            yield db
            sanitize_database(db, groups, delta=delta)
            if dest is None:
                return
            db.commit()
            if optimize:
                db.execute("PRAGMA main.optimize")
            db.execute("VACUUM")
        staged.replace(dest)


# Logical schema v1 must retain the column shape of the published ASR base.
# Never project operational diagnostics from upstream, even for legacy schemas.
# Retain their nullable public columns for existing restore clients.
ASR_REDACTED = {"audio_path", "asr_server_url", "asr_error", "asr_message", "asr_task_id", "audio_error"}
ASR_PATHS = ("video_rel_path", "video_path", "txt_path", "srt_path", "json_path")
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


def insert_sql(table, columns, *, replace=False):
    verb = "INSERT OR REPLACE" if replace else "INSERT"
    names = ",".join(f'"{name}"' for name in columns)
    return f"{verb} INTO {table} ({names}) VALUES ({','.join('?' for _ in columns)})"


def completed_transcripts(row, root, *, include_json=True):
    """Validate declared outputs before either baseline or delta selection."""
    import json
    group = row["source_group"]
    files = {}
    for ext in ("txt", "srt", "json"):
        raw = dict(row).get(ext + "_path")
        if ext == "json" and (not raw or not include_json):
            continue
        name = Path(str(raw or "").replace(chr(92), "/")).name
        path = root / group / name
        if not name or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"[asr] INCOMPLETE: {group}/{row['video_id']} missing non-empty .{ext}")
        if ext == "json":
            try:
                json.loads(path.read_bytes())
            except ValueError as exc:
                raise ValueError(f"[asr] INCOMPLETE: {group}/{row['video_id']} invalid JSON") from exc
        files[ext + "_file"] = path
    return files


def export_asr_db(src: Path, dest: Path, transcripts_dir: Path, groups, *, changes=None) -> dict:
    with closing(sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)) as source, \
            public_database(dest, groups, delta=changes is not None) as target:
        fields = ",".join(f'"{name}" {kind}' for name, kind in ASR_COLUMNS.items())
        target.execute(f"CREATE TABLE media_items ({fields}, UNIQUE(source_group,video_id))")
        target.execute("CREATE TABLE pipeline_runs (id INTEGER PRIMARY KEY, source_group TEXT, started_at TEXT, finished_at TEXT, config_json TEXT, params_json TEXT)")
        available = {r[1] for r in source.execute("PRAGMA table_info(media_items)")}
        if not {"source_group", "video_id"}.issubset(available):
            raise ValueError("ASR input lacks entity keys")
        readable = available - ASR_REDACTED
        where = f"source_group IN ({','.join('?' for _ in groups)})"
        if changes is not None:
            readable.difference_update(ASR_PATHS)
            source.execute("CREATE TEMP TABLE selected_ids (item INTEGER PRIMARY KEY)")
            source.executemany("INSERT INTO selected_ids VALUES (?)", ((key,) for key in changes))
            where += " AND id IN (SELECT item FROM temp.selected_ids)"
        selected = [c for c in ASR_COLUMNS if c in readable]
        names = ",".join(f'"{c}"' for c in selected)
        query = f"SELECT {names} FROM media_items WHERE {where}"
        insert = insert_sql("media_items", ASR_COLUMNS)
        for values in source.execute(query, list(groups)):
            row = dict(zip(selected, values))
            grp = row["source_group"]
            if changes is not None:
                item, paths = changes[row["id"]]
                if (grp, str(row["video_id"])) != (item["group"], item["video_id"]):
                    raise ValueError("ASR delta entity does not match source row")
                row.update((col, paths[col]) for col in ASR_PATHS)
            else:
                for col in ASR_PATHS:
                    raw = row.get(col) or (row.get("video_rel_path") if col == "video_path" else "")
                    name = Path(str(raw).replace(chr(92), '/')).name if raw else ""
                    if col.startswith("video"):
                        row[col] = (name if col == "video_rel_path" else f"videos/{grp}/{name}") if name else None
                    else:
                        row[col] = f"data/transcripts/{grp}/{name}" if name and (transcripts_dir / grp / name).is_file() else None
            target.execute(insert, [row.get(c) for c in ASR_COLUMNS])
        if changes is not None and target.total_changes != len(changes):
            raise ValueError("ASR delta contains missing or out-of-scope rows")
        upstream_tables = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {"excluded_columns": sorted(available - ASR_COLUMNS.keys()),
                "excluded_tables": sorted(upstream_tables - {"media_items", "pipeline_runs", "sqlite_sequence"}),
                "policy_version": POLICY_VERSION}


POLISHED_COLUMNS = {
    "id": "INTEGER PRIMARY KEY",
    **dict.fromkeys(("source_group", "video_id"), "TEXT NOT NULL"),
    "upload_date": "TEXT",
    "title": "TEXT NOT NULL",
    "source_url": "TEXT",
    "duration_sec": "REAL",
    "part_count": "INTEGER NOT NULL",
    **dict.fromkeys(("polished_md_path", "status"), "TEXT NOT NULL"),
    "model_id": "TEXT",
    **dict.fromkeys(("input_chars", "output_chars", "output_bytes"), "INTEGER NOT NULL"),
    "output_sha256": "TEXT NOT NULL",
    "updated_at": "TEXT",
}


def export_polished_db(rows: list[dict], dest: Path | None, groups) -> dict:
    """Create a lightweight sanitized polished.db from validated public row dicts."""
    with polished_database(rows, dest, groups):
        return {"exported_rows": len(rows), "policy_version": POLICY_VERSION}


@contextmanager
def polished_database(rows, dest, groups):
    """Share SQL constraints and full validation with in-memory delta detection."""
    insert_cols = [c for c in POLISHED_COLUMNS if c != "id"]
    with public_database(dest, groups) as target:
        col_defs = ", ".join(f'"{k}" {v}' for k, v in POLISHED_COLUMNS.items())
        target.execute(f'CREATE TABLE polished_documents ({col_defs}, UNIQUE("source_group", "video_id"))')
        # Keep the same group/status scan order when video IDs and rendered names sort differently.
        target.execute('CREATE INDEX idx_polished_group_status ON polished_documents("source_group", "status")')
        if dest is not None:
            target.execute('CREATE INDEX idx_polished_upload_date ON polished_documents("upload_date")')
            target.execute('CREATE INDEX idx_polished_md_path ON polished_documents("polished_md_path")')
        insert = insert_sql("polished_documents", insert_cols)
        allowed = set(groups)
        for item in rows:
            grp = item.get("source_group")
            if grp not in allowed:
                raise ValueError(f"Unexpected creator group in polished export: {grp!r}")
            md_path = str(item.get("polished_md_path") or "")
            if not md_path.startswith(f"data/polished/{grp}/") or not md_path.endswith(".md"):
                raise ValueError(f"Invalid polished_md_path: {md_path!r}")
            validate_file_path(md_path)
            part_count = int(item.get("part_count") or 0)
            if part_count < 1:
                raise ValueError(f"Invalid part_count for {grp}/{item.get('video_id')}: {part_count!r}")
            target.execute(insert, [part_count if c == "part_count" else item.get(c) for c in insert_cols])
        yield target


def encode_comments(rows):
    """Produce the compact fingerprint and public JSON from sorted canonical SQL rows."""
    # JSON escapes literal control characters. These two separators cannot occur in strings.
    encoded = json.dumps(rows, ensure_ascii=False, separators=("\x1e", "\x1f"))
    if rows and all(rows) and "\x1f{" not in encoded and "\x1f[" not in encoded:
        compact = encoded.replace("\x1e", ",").replace("\x1f", ":")
        body = encoded[2:-2].replace("}\x1e{", "\n  },\n  {\n    ")
        pretty = "[\n  {\n    " + body.replace("\x1e", ",\n    ").replace("\x1f", ": ") + "\n  }\n]\n"
    else:
        compact = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        pretty = json.dumps(rows, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    return hashlib.sha256(compact.encode()).hexdigest(), pretty


def render_comments(rows, paths, *, json_text=None):
    """Return exact sanitized file bytes, including empty carriers."""
    from entity_index import stable_content
    if json_text is None:
        rows = [sanitize_value({k: v for k, v in dict(r).items() if k != "id"}) for r in rows]
        _, json_text = encode_comments(stable_content(rows))
    result = {}
    for arc in paths:
        validate_file_path(arc)
        if arc.lower().endswith(".json"):
            text = json_text
        elif arc.lower().endswith(".md"):
            text = "\n\n".join(str(r.get("author_name") or "") + ": " + str(r.get("content") or "") for r in rows) + "\n"
            assert_public(text, "comment markdown")
        else:
            continue
        result[arc] = text_bytes(text)
    return result


def synchronize_comment_files(db: Path, files: dict[str, Path], staging_root: Path | None = None) -> None:
    """Render carrier files from exported SQL, including emptied carriers.

    This mutates only frozen staging files and the supplied archive-path map.
    """
    first_arc = next(iter(files), None)
    root = staging_root or (files[first_arc].parents[len(first_arc.split('/')) - 1] if first_arc else db.parent / "files")
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        for (group, kind, oid), paths, rows in archive_carriers(conn, files):
            if not paths:
                base = comment_stem(group, kind, oid)
                paths = [base + ".json", base + ".md"]
            for arc, data in render_comments(rows, paths).items():
                target = files.get(arc, root / arc)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                files[arc] = target


FORBIDDEN_TOKENS: tuple[str, ...] = (
    "/opt/",
    "C:\\",
    "D:\\",
    "c:\\",
    "d:\\",
    "ChosenEcho",
    "SESSDATA",
    "bili_jct",
    "buvid3",
    "modal.run",
    "127.0.0.1",
    "localhost:",
    "182.92.",
    "ghp_",
    "github_pat_",
)


_FORBIDDEN = re.compile("|".join(map(re.escape, FORBIDDEN_TOKENS)))


def verify_text_file_sanitized(path: Path, raw: bytes | None = None) -> None:
    if path.suffix.lower() in IMAGE_EXTENSIONS or path.suffix.lower() in (".db", ".gz"):
        return
    text = (path.read_bytes() if raw is None else raw).decode("utf-8", errors="ignore")
    for tok in FORBIDDEN_TOKENS:
        if tok in text:
            raise RuntimeError(f"Sanitization check FAILED in {path} at offset {text.index(tok)}")
