"""Published entity fingerprints and deterministic index persistence.

Fingerprint version 1 preserves the original normalization and byte encoding.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import sqlite3
from pathlib import Path

from archive_common import sha256_file
from export_constants import ALLOWED_GROUPS, PRIVATE_KEYS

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
    if isinstance(value, dict):
        return {k: stable_content(v) for k, v in sorted(value.items())
                if k not in NOISE_FIELDS and k.lower() not in PRIVATE_KEYS and not k.endswith("_relpath")
                and not k.endswith("_path")}
    if isinstance(value, list):
        return [stable_content(v) for v in value]
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            return value
        if isinstance(decoded, (dict, list)):
            return stable_content(decoded)
    return value


def content_digest(value) -> str:
    # SQLite surrogate row IDs may change across restores; JSON content IDs remain.
    if isinstance(value, dict):
        value = {key: val for key, val in value.items() if key != "id"}
    elif isinstance(value, list):
        value = [{key: val for key, val in row.items() if key != "id"}
                 if isinstance(row, dict) else row for row in value]
    return hashlib.sha256(json.dumps(stable_content(value), ensure_ascii=False,
                          sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def polished_public_row(row: dict) -> dict:
    """Compare exported fields, retaining paths but ignoring row IDs and timestamps.

    Surrogate IDs change when exporting subsets or merging deltas. Keep this
    separate from v1 fingerprints, which omit paths and normalize JSON strings.
    """
    return {key: value for key, value in row.items() if key not in {"id", "updated_at"}}


def load_item_index(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    records = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            if "entity_key" in record:
                key = record["entity_key"]
                if key in records:
                    raise ValueError(f"Duplicate entity key in {path.name}: {key}")
                if record.get("group") not in ALLOWED_GROUPS:
                    raise ValueError(f"Unexpected creator in {path.name}: {key}")
                records[key] = record
    return records


def item_index_initialized(path: Path) -> bool:
    if not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            if "_meta" in record:
                return record["_meta"].get("initialized") is True
    return False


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


def entity_record(group: str, entity_type: str, item_id: str, content,
                  files: list[Path], root: Path, **extra) -> dict:
    prefix = extra.pop("file_prefix", "")
    file_hashes, file_sizes = {}, {}
    for fp in files:
        rel = prefix + fp.relative_to(root).as_posix()
        file_hashes[rel] = sha256_file(fp)
        file_sizes[rel] = fp.stat().st_size
    return {"entity_key": f"{group}:{entity_type}:{item_id}", "group": group,
            "entity_type": entity_type, "item_id": item_id,
            "fingerprint_version": FINGERPRINT_VERSION,
            "content_sha256": content_digest(content),
            "files": dict(sorted(file_hashes.items())), "file_sizes": file_sizes,
            "last_release_tag": "", **extra}


def record_changed(record: dict, previous: dict | None) -> bool:
    return previous is None or any(record.get(k) != previous.get(k) for k in
           ("fingerprint_version", "content_sha256", "files"))


def build_baseline_records(stream: str, db: Path, files: dict[str, Path], tag: str) -> list[dict]:
    """Build the same entity digest records used by incremental publication."""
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
                    polished_row=row,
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
