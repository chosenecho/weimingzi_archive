"""Shared fixed-input preparation and Markdown normalization for video-centric polished releases."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import sqlite3
import stat
from contextlib import closing, nullcontext
from pathlib import Path

from archive_common import BILI_PART_RE, DATE_PREFIX_RE, make_source_url as source_url

from entity_index import FINGERPRINT_VERSION, content_digest, polished_content, polished_public_row
from export_policy import assert_public, sanitize_value
from source_snapshot import create_snapshot

TRAILING_ID_RE = re.compile(r"\s*\[[0-9A-Za-z_-]+\]\s*$")


def _public_metadata(value):
    """Sanitize structured strings before they reach Markdown, SQL or CSV."""
    if isinstance(value, str) and value.lstrip(" \t\r\n").startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return value
        if isinstance(parsed, (dict, list)):
            return json.dumps(
                sanitize_value(parsed, "polished metadata"),
                ensure_ascii=False,
                sort_keys=True,
            )
    return value


def canonical_video_id(video_id: str) -> str:
    text = (video_id or "").strip()
    m = BILI_PART_RE.match(text)
    return m.group(1) if m else text


def make_source_url(group: str, video_id: str) -> str:
    return source_url(group, canonical_video_id(video_id))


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
    if body.startswith("# "):
        return f"{body}\n"
    return f"# {title}\n\n{body}\n"


def load_video_catalog_map(repo_root: Path, groups: list[str], *, suffix=".csv") -> dict[tuple[str, str], dict]:
    """Prefer video metadata. Aggregate ASR parts only for missing videos."""
    mapping = {}
    for group in groups:
        for prefix in ("videos", "asr"):
            path = repo_root / "catalog" / f"{prefix}_{group}{suffix}"
            if not path.is_file():
                continue
            parts = {}
            with path.open(encoding="utf-8", newline="") as handle:
                for raw in csv.DictReader(handle):
                    row = {key: _public_metadata(value) for key, value in raw.items()}
                    vid = canonical_video_id(str(row.get("video_id") or ""))
                    key = group, vid
                    if not vid or (prefix == "asr" and key in mapping):
                        continue
                    duration = row.get("duration_sec")
                    seconds = float(duration) if duration not in (None, "") else None
                    date = str(row.get("upload_date") or "")[:10]
                    if prefix == "asr" and key in parts:
                        entry = parts[key]
                        if seconds is not None:
                            entry["duration_sec"] = (entry["duration_sec"] or 0.0) + seconds
                        if date and (not entry["upload_date"] or date < entry["upload_date"]):
                            entry["upload_date"] = date
                        continue
                    title = str(row.get("title") or "").strip()
                    url = str(row.get("source_url") or "").strip()
                    if prefix == "asr":
                        title, url = clean_heading_title(row.get("title"), vid), ""
                    parts[key] = dict(video_id=vid, upload_date=date, title=title,
                                      duration_sec=seconds, source_url=url or make_source_url(group, vid))
            mapping.update(parts)
    return mapping


def query_polish_state(
    state_db: Path, groups: list[str], *, strict: bool = True
) -> tuple[list[dict], str]:
    """Read video-level records from upstream state.db in a single consistent snapshot."""
    if not state_db.is_file():
        raise FileNotFoundError(f"Polish state database not found: {state_db}")
    placeholders = ",".join("?" for _ in groups)
    uri = f"{state_db.resolve().as_uri()}?mode=ro"
    rows: list[dict] = []
    sql = f"""
        SELECT source_group, video_id, publish_date, title, part_count, status,
               model_id, input_chars, output_chars, output_path, output_sha256, updated_at
        FROM videos WHERE source_group IN ({placeholders})
        ORDER BY source_group, publish_date, video_id
    """
    # A single SELECT holds its read snapshot for the life of the cursor.
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute(sql, groups):
            if row["status"] == "completed" and not row["output_path"]:
                raise FileNotFoundError(f"Missing output_path: {row['source_group']}/{row['video_id']}")
            if row["status"] == "completed":
                rows.append(dict(row))
            elif strict:
                raise RuntimeError(
                    f"Unfinished video in polish state.db: group={row['source_group']} "
                    f"video_id={row['video_id']} status={row['status']}"
                )
    digest = hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return rows, digest


def prepare_polished(
    polish_root: Path,
    repo_root: Path,
    groups: list[str],
    out_dir: Path,
    *,
    lock=None,
    strict: bool = True,
    previous=None,
    parallel=False,
):
    # The lock is honored for discovery through readback. Merely supplying a lock
    # does not prove that upstream writers participate in its protocol.
    with lock if lock is not None else nullcontext():
        return _prepare_polished(polish_root, repo_root, groups, out_dir, strict, previous, parallel)


def _prepare_polished(polish_root, repo_root, groups, out_dir, strict, previous, parallel):
    state_db = polish_root / ".data/state.db"
    state_rows, before_db_digest = query_polish_state(state_db, groups, strict=strict)
    if not state_rows and strict:
        raise RuntimeError(f"No completed videos found in {state_db} for {groups}")

    def discover_inputs():
        # Resolve common parent directories once per observation, never across observations.
        parents, files = {}, {}
        for row in state_rows:
            path = polish_root / str(row["output_path"])
            parent = path.parent
            if parent not in parents:
                parents[parent] = parent.resolve()
            src = parents[parent] / path.name
            try:
                mode = src.lstat().st_mode
                if stat.S_ISLNK(mode):
                    src = src.resolve()
                    mode = src.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                mode = 0
            if stat.S_ISREG(mode):
                files[f"data/polished_raw/{row['source_group']}/{path.name}"] = src
            else:
                raise FileNotFoundError(f"Missing polished output file for {row['source_group']}/{row['video_id']}: {path}")
        for group in groups:
            for prefix in ("videos", "asr"):
                csv_path = repo_root / "catalog" / f"{prefix}_{group}.csv"
                if csv_path.is_file():
                    files[f"catalog/{prefix}_{group}.txt"] = csv_path
        return files

    buffer = {}
    snapshot = create_snapshot({"polished_state": state_db}, discover_inputs, out_dir / "inputs", buffer=buffer,
                               overlap_db="polished_state" if parallel else None)
    video_catalog = load_video_catalog_map(out_dir / "inputs/files", groups, suffix=".txt")
    seen = set()
    rendered_root = out_dir / "rendered"
    if rendered_root.exists():
        shutil.rmtree(rendered_root)
    rendered_root.mkdir(parents=True, exist_ok=True)

    rendered_files: dict[str, Path] = {}
    group_entries: dict[str, list[tuple[Path, str]]] = {g: [] for g in groups}
    db_rows: list[dict] = []

    for row in state_rows:
        row = {key: _public_metadata(value) for key, value in row.items()}
        grp = row["source_group"]
        vid = canonical_video_id(str(row["video_id"]))
        base_name = Path(str(row["output_path"])).name
        raw_key = f"data/polished_raw/{grp}/{base_name}"
        source_path = snapshot.files.get(raw_key)
        if source_path is None:
            raise FileNotFoundError(f"Missing polished file: {grp}/{vid}")
        raw = buffer[source_path] if source_path in buffer else source_path.read_bytes()
        if not raw.strip() or snapshot.source_hashes[raw_key] != row["output_sha256"]:
            raise ValueError(f"[polished] INCOMPLETE: source SHA-256 mismatch or empty file {grp}/{vid}")
        raw_body = raw.decode("utf-8")

        meta = video_catalog.get((grp, vid)) or {}
        heading_title = clean_heading_title(meta.get("title"), str(row.get("title") or vid))
        upload_date = str(meta.get("upload_date") or "").strip() or str(row.get("publish_date") or "")[:10]
        raw_dur = meta.get("duration_sec")
        dur_val = round(float(raw_dur), 2) if raw_dur not in (None, "") else None
        src_url = str(meta.get("source_url") or "").strip() or make_source_url(grp, vid)

        if not base_name.lower().endswith(".md"):
            base_name = (base_name[:-4] if base_name.lower().endswith(".txt") else base_name) + ".md"
        md_arc = f"data/polished/{grp}/{base_name}"
        # Distinct source directories can collapse onto one Windows output path.
        if (key := md_arc.lower()) in seen:
            raise ValueError(f"Duplicate rendered markdown path: {md_arc}")
        seen.add(key)
        md_text = render_markdown_document(heading_title, raw_body)
        assert_public(md_text, f"markdown:{md_arc}")
        rendered = md_text.encode("utf-8")
        out_sha = hashlib.sha256(rendered).hexdigest()
        current = dict(
            source_group=grp, video_id=vid, upload_date=upload_date or None, title=heading_title,
            source_url=src_url or None, duration_sec=dur_val, part_count=int(row["part_count"]),
            polished_md_path=md_arc, status=row["status"], model_id=row.get("model_id") or None,
            input_chars=int(row["input_chars"]), output_chars=len(md_text.strip()), output_bytes=len(rendered),
            output_sha256=out_sha, updated_at=row.get("updated_at") or None,
        )
        # Preserve full SQL validation and row numbering even for unchanged documents.
        db_rows.append(current)
        old = previous.get(f"{grp}:polished:{vid}") if previous else None
        if (old and old.get("fingerprint_version") == FINGERPRINT_VERSION
                and old.get("files") == {md_arc: out_sha}
                and old.get("content_sha256") == content_digest(polished_content(current))
                and polished_public_row(old["polished_row"]) == polished_public_row(current)):
            continue
        md_dest = rendered_root / md_arc
        md_dest.parent.mkdir(parents=True, exist_ok=True)
        md_dest.write_bytes(rendered)
        rendered_files[md_arc] = md_dest
        group_entries[grp].append((md_dest, md_arc))

    _, after_db_digest = query_polish_state(state_db, groups, strict=strict)
    if after_db_digest != before_db_digest:
        raise RuntimeError("Polish state.db changed during snapshot")

    db_rows.sort(key=lambda r: (r["source_group"], r["upload_date"] or "", r["polished_md_path"], r["video_id"]))

    def inventory_digest(files):
        # Polished v2 uses the default JSON separators and ASCII escaping.
        return hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()

    return db_rows, rendered_files, group_entries, snapshot.public_metadata(inventory_digest)
