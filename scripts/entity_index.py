"""Published entity fingerprints and deterministic index persistence.

Fingerprint version 1 preserves the original normalization and byte encoding.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import closing, nullcontext
import hashlib
import json
import sqlite3
from pathlib import Path

from archive_common import ALLOWED_GROUPS, PRIVATE_KEYS, file_fingerprint, jsonl_records

FINGERPRINT_VERSION = 1


NOISE_FIELDS = frozenset({
    "fetched_at", "updated_at", "archived_at", "asr_finished_at",
    "created_at", "started_at", "finished_at", "last_checked_at", "downloaded_at",
    "view_count", "like_count", "comment_count", "reply_count", "forward_count",
    "follower", "following", "archive_views", "likes", "play", "view", "like",
    "reply", "favorite", "coin", "share", "danmaku", "stat", "stats",
    "video_path", "audio_path", "asr_server_url", "asr_task_id",
    "asr_attempts", "asr_error", "asr_message", "asr_mode", "asr_progress",
    "asr_started_at", "asr_updated_at", "audio_started_at", "audio_finished_at",
    "audio_status", "audio_error", "audio_format", "audio_preset", "audio_size_bytes",
    "video_mtime", "video_size_bytes",
})


def stable_content(value):
    if value is None or type(value) is int:
        return value
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except (ValueError, TypeError):
                return value
            return stable_content(decoded)
        return value
    if isinstance(value, dict):
        return {k: stable_content(v) for k, v in sorted(value.items())
                if k not in NOISE_FIELDS and k.lower() not in PRIVATE_KEYS and not k.endswith("_relpath")
                and not k.endswith("_path")}
    if isinstance(value, list):
        return [stable_content(v) for v in value]
    return value


def canonical_content(value):
    # SQLite surrogate row IDs may change across restores; JSON content IDs remain.
    if isinstance(value, dict):
        value = {key: val for key, val in value.items() if key != "id"}
    elif isinstance(value, list):
        # SQL batches have the same columns. Filter and sort the schema just once.
        if value and isinstance(value[0], dict):
            keys = value[0].keys()
            if all(isinstance(row, dict) and row.keys() == keys for row in value):
                public = stable_content(dict.fromkeys(k for k in keys if k != "id"))
                return [{k: stable_content(row[k]) for k in public} for row in value]
        value = [{key: val for key, val in row.items() if key != "id"}
                 if isinstance(row, dict) else row for row in value]
    return stable_content(value)


def content_digest(value) -> str:
    return hashlib.sha256(json.dumps(canonical_content(value), ensure_ascii=False,
                          sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def polished_public_row(row: dict) -> dict:
    """Compare exported fields, retaining paths but ignoring row IDs and timestamps.

    Surrogate IDs change when exporting subsets or merging deltas. Keep this
    separate from v1 fingerprints, which omit paths and normalize JSON strings.
    """
    return {key: value for key, value in row.items() if key not in {"id", "updated_at"}}


def index_rows(path: Path):
    if path.is_file():
        with path.open(encoding="utf-8") as lines:
            for line in lines:
                if line.strip():
                    yield json.loads(line)


def load_item_index(path: Path, *, raw=None) -> dict[str, dict]:
    records = {}
    for record in index_rows(path) if raw is None else jsonl_records(raw):
        if "entity_key" not in record:
            continue
        key = record["entity_key"]
        if key in records:
            raise ValueError(f"Duplicate entity key in {path.name}: {key}")
        if record.get("group") not in ALLOWED_GROUPS:
            raise ValueError(f"Unexpected creator in {path.name}: {key}")
        records[key] = record
    return records


def item_index_initialized(path: Path) -> bool:
    return next((r["_meta"].get("initialized") is True for r in index_rows(path) if "_meta" in r), False)


def write_item_index(path: Path, records) -> None:
    if isinstance(records, dict):
        records = records.values()
    rows = sorted(records, key=lambda r: r["entity_key"])
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"_meta": {"schema_version": 1, "initialized": True}}, sort_keys=True)
    text += "\n" + "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def entity_key(group, entity_type, item_id):
    return f"{group}:{entity_type}:{item_id}"


def entity_record(group: str, entity_type: str, item_id: str, content,
                  files: list[Path] | dict[str, Path | bytes], root: Path | None = None, *, digest=None, buffer=None, fingerprints=None, **extra) -> dict:
    prefix = extra.pop("file_prefix", "")
    file_hashes, file_sizes = {}, {}

    def archive_name(fp):
        # Exact path components handle the common case. Retain pathlib's
        # case-insensitive Windows comparison and out-of-root rejection.
        depth = len(root.parts)
        relative = ("/".join(fp.parts[depth:]) if depth and fp.parts[:depth] == root.parts and len(fp.parts) > depth
                    else fp.relative_to(root).as_posix())
        return prefix + relative

    entries = files.items() if isinstance(files, dict) else ((archive_name(fp), fp) for fp in files)
    for rel, fp in entries:
        data = fp if isinstance(fp, bytes) else buffer.get(fp) if buffer else None
        if fingerprints is not None:
            file_hashes[rel], file_sizes[rel] = fingerprints[rel]
        elif data is not None:
            file_hashes[rel] = hashlib.sha256(data).hexdigest()
            file_sizes[rel] = len(data)
        else:
            file_hashes[rel], file_sizes[rel] = file_fingerprint(fp)
    return {"entity_key": entity_key(group, entity_type, item_id), "group": group,
            "entity_type": entity_type, "item_id": item_id,
            "fingerprint_version": FINGERPRINT_VERSION,
            "content_sha256": digest or content_digest(content),
            "files": dict(sorted(file_hashes.items())), "file_sizes": file_sizes,
            "last_release_tag": "", **extra}


def record_changed(record: dict, previous: dict | None) -> bool:
    if previous is None or any(record.get(k) != previous.get(k) for k in
                               ("fingerprint_version", "content_sha256", "files")):
        return True
    # Legacy indexes may lack a public SQL row. Bootstrap verifies their v1 digest first.
    old = previous.get("polished_row")
    return bool(old) and polished_public_row(record["polished_row"]) != polished_public_row(old)


def change_operation(record, previous):
    old = previous.get(record["entity_key"])
    if record_changed(record, old):
        return "update" if old else "add"


def choose_changes(items, previous, *, new_only=False):
    return [dict(item, operation=op) for item in items
            if (op := change_operation(item["entity_record"], previous)) and (not new_only or op == "add")]


def polished_content(row):
    return {k: row[k] for k in ("video_id", "upload_date", "title", "part_count",
                                "status", "model_id", "input_chars", "output_chars")}


def build_baseline_records(stream: str, db: Path | sqlite3.Connection,
                           files: dict[str, Path] | Callable[[str, str], Path | bytes],
                           tag: str, *, changed_only=False, fingerprints=None) -> list[dict]:
    """Build the same entity digest records used by incremental publication."""
    records = []
    source = (nullcontext(db) if isinstance(db, sqlite3.Connection)
              else closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)))
    with source as conn:
        conn.row_factory = sqlite3.Row
        def record(group, kind, key, content, arcs, **extra):
            # Hash the declared archive paths once, independent of staging layout.
            names = sorted(set(arcs))
            paths = ({a: files(group, a) for a in names} if callable(files)
                     else {a: files[a] for a in names if a in files})
            records.append(entity_record(group, kind, str(key), content, paths, fingerprints=fingerprints,
                                         last_release_tag=tag, **extra))
        if stream == "asr":
            for r in conn.execute("SELECT * FROM media_items WHERE source_group IN (?,?)", ALLOWED_GROUPS):
                row = dict(r)
                record(row["source_group"], "asr", row["video_id"], {k: row[k] for k in ("video_id", "title", "duration_sec", "asr_status")}, [row[k] for k in ("txt_path", "srt_path", "json_path") if row[k]], duration_sec=row["duration_sec"] or 0)
        elif stream == "polished":
            for r in conn.execute("SELECT * FROM polished_documents WHERE source_group IN (?,?)", ALLOWED_GROUPS):
                if changed_only and r["polished_md_path"] not in files:
                    continue
                row = dict(r)
                record(row["source_group"], "polished", row["video_id"], polished_content(row),
                       [row["polished_md_path"]], polished_row=row, status=row["status"],
                       part_count=row["part_count"], output_chars=row["output_chars"])
        else:
            raise ValueError(f"Unsupported entity stream: {stream}")
    return records
