"""Published entity fingerprints and deterministic index persistence.

Fingerprint version 1 preserves the original normalization and byte encoding.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable
from contextlib import closing, nullcontext
import re
import hashlib
import json
import sqlite3
from pathlib import Path

from archive_schema import SUPPLEMENTAL, PARENTS, parent_oid
from archive_common import ALLOWED_GROUPS, GROUP_PLATFORMS, PRIVATE_KEYS, file_fingerprint, jsonl_records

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
    file_hashes, file_sizes, semantic = {}, {}, {}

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
        if rel.startswith("data/archive/") and rel.lower().endswith((".json", ".md")) and entity_type != "comments":
            raw = data if data is not None else fp.read_bytes()
            if rel.lower().endswith(".json"):
                try:
                    parsed = json.loads(raw)
                except (ValueError, UnicodeError):
                    pass
                else:
                    if stable_content(parsed) != parsed:
                        semantic[rel] = content_digest({"document": parsed})
            else:
                # Strip only standalone exported counters, never inline prose.
                text = raw.decode("utf-8")
                filtered = re.sub(r"(?m)^(播放量|点赞数|评论数|转发数|粉丝数|view_count|like_count)[：:] *[0-9,]+ *$", r"\1", text)
                if filtered != text:
                    semantic[rel] = hashlib.sha256(filtered.encode()).hexdigest()
        if fingerprints is not None:
            file_hashes[rel], file_sizes[rel] = fingerprints[rel]
        elif data is not None:
            file_hashes[rel] = hashlib.sha256(data).hexdigest()
            file_sizes[rel] = len(data)
        else:
            file_hashes[rel], file_sizes[rel] = file_fingerprint(fp)
    if semantic:
        extra["semantic_files"] = semantic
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
    if old and old.get("semantic_files") and record.get("semantic_files"):
        if (old["content_sha256"] == record["content_sha256"]
                and old["fingerprint_version"] == record["fingerprint_version"]
                and old["files"] | old["semantic_files"] == record["files"] | record["semantic_files"]):
            return None
    if record_changed(record, old):
        return "update" if old else "add"


def choose_changes(items, previous, *, new_only=False):
    return [dict(item, operation=op) for item in items
            if (op := change_operation(item["entity_record"], previous)) and (not new_only or op == "add")]


class ArchivePaths:
    """Index a frozen inventory by path prefix and literal bracketed video IDs."""

    def __init__(self, files):
        self.paths = sorted(files)
        self.files = files
        self.by_video = defaultdict(list)
        for path in self.paths:
            for token in set(re.findall(r"\[([^\[\]]*)\]", Path(path).name)):
                self.by_video[token].append(path)

    def under(self, prefix):
        for i in range(bisect_left(self.paths, prefix), len(self.paths)):
            path = self.paths[i]
            if not path.startswith(prefix):
                break
            yield path

    def tagged(self, prefix, vid):
        if "[" in vid or "]" in vid:
            return {p for p in self.under(prefix) if f"[{vid}]" in Path(p).name}
        return {p for p in self.by_video.get(vid, ()) if p.startswith(prefix)}

    def video(self, prefix, row):
        selected = self.tagged(prefix, str(row["video_id"]))
        info = row.get("info_json_relpath") or ""
        if info.endswith(".info.json") and info[:-10]:
            selected.update(self.under(prefix + info[:-10] + "."))
        for col in ("info_json_relpath", "subtitle_relpath", "thumbnail_relpath"):
            if row.get(col) is not None:
                path = prefix + row[col]
                if path in self.files:
                    selected.add(path)
        return selected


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
            for item in supplemental_items(conn, files):
                records.append(dict(item["entity_record"], last_release_tag=tag))
            for (group, kind, oid), arcs, rows in archive_carriers(conn, files, record):
                record(group, "comments", f"{kind}:{oid}", rows, arcs, carrier_kind=kind,
                       oid=oid, comment_stats=comment_stats(rows))
    return records


def comment_stats(rows):
    return dict(comments=len(rows), carriers=int(bool(rows)),
                pinned=sum(int(r.get("is_pinned") or 0) for r in rows),
                up_comments=sum(int(r.get("is_up") or 0) for r in rows),
                date_max=max((str(r.get("published_at") or "")[:10] for r in rows), default=""))


def comment_keys(conn, parents):
    """Include standalone carriers. Check the entire projection before filtering rows."""
    cursor = conn.cursor()
    cursor.row_factory = None
    keys = set(parents)
    keys.update(cursor.execute("SELECT DISTINCT target_id,carrier_kind,oid FROM comments"))
    if any(group not in ALLOWED_GROUPS for group, _, _ in keys):
        raise ValueError("Unexpected creator in database table: comments")
    return sorted(keys)


def comment_batches(conn, parents, cache=None, *, validate=None, selected=False):
    keys = parents if selected else comment_keys(conn, parents)
    cursor = conn.cursor()
    cursor.row_factory = None
    names = [col[0] for col in cursor.execute("SELECT * FROM comments LIMIT 0").description]
    if validate and (names[:4] != ["id", "target_id", "carrier_kind", "oid"] or any(c.endswith("_json") for c in names)):
        raise ValueError("Unexpected public comments schema")
    # Derive the fingerprint projection from the v1 rules once per SQL schema.
    public = stable_content(dict.fromkeys(name for name in names if name != "id")) if validate else names
    fields = [(name, names.index(name)) for name in public]
    checked = set()
    for key in keys:
        cursor.execute("SELECT * FROM comments WHERE target_id=? AND carrier_kind=? AND oid=? ORDER BY rpid", key)
        rows = cursor.fetchall()
        structured = validate and validate("comments", names, rows, checked)
        if cache and cache.skip(key, names, rows):
            continue
        for i, row in enumerate(rows):
            rows[i] = {name: row[index] for name, index in fields}
        # Markdown and statistics always use the original SQL values.
        yield key, rows, canonical_content(rows) if structured else rows


def is_comment(path):
    name = (path.name if isinstance(path, Path) else path.rsplit("/", 1)[-1]).lower()
    return ".comments." in name or name in {"comments.md", "comments.json"}


def comment_stem(group, kind, oid):
    return f"data/archive/{GROUP_PLATFORMS[group]}/{group}/comments/{kind}-{oid}.comments"


def archive_carriers(conn, files, record=None):
    """Use identical parent and path matching when rendering files and indexing them."""
    inventory = ArchivePaths(files)
    carriers = {}
    for table, (kind, key, _) in PARENTS.items():
        for r in conn.execute(f'SELECT * FROM "{table}" WHERE target_id IN (?,?)', ALLOWED_GROUPS):
            row = dict(r)
            group = row["target_id"]
            platform = GROUP_PLATFORMS[group]
            prefix = f"data/archive/{platform}/{group}/"
            if table == "videos":
                selected = inventory.video(prefix, row)
            else:
                folder = (row.get("folder_relpath") or "").rstrip('/')
                selected = list(inventory.under(prefix + folder + '/')) if folder else []
            cfiles = {a for a in selected if is_comment(a)}
            oid = parent_oid(table, row)
            carriers[(group, kind, oid)] = cfiles
            if record is not None:
                record(group, kind, row[key], row, [a for a in selected if a not in cfiles], comment_oid=oid)
    for key, rows, _ in comment_batches(conn, carriers):
        prefix = comment_stem(*key) + "."
        yield key, sorted(set(carriers.get(key, ())).union(inventory.under(prefix))), rows


def supplemental_items(conn, files):
    """Profiles own the profile directory. Numeric interaction snapshots have no trigger of their own."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, (kind, keys) in SUPPLEMENTAL.items():
        if table not in tables:
            continue
        seen = set()
        for r in conn.execute(f"SELECT * FROM {table} WHERE target_id IN (?,?) ORDER BY target_id,{','.join(keys)}",
                              ALLOWED_GROUPS):
            row = dict(r)
            group = row["target_id"]
            key = ":".join(str(row[k]) for k in keys)
            if (group, key) in seen:
                continue
            seen.add((group, key))
            selected = {}
            if table == "profiles":
                prefix = f"data/archive/{GROUP_PLATFORMS[group]}/{group}/"
                refs = {prefix + str(row[k]).replace(chr(92), "/") for k in ("avatar_relpath", "banner_relpath")
                        if row.get(k)}
                selected = {name: path for name, path in files.items()
                            if name.startswith(prefix + "profile/") or name in refs}
            record = entity_record(group, kind, key, row, selected)
            yield dict(group=group, table=table, row=row, files=list(selected.values()), entity_record=record)
