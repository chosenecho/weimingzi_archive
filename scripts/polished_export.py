"""Shared fixed-input preparation and Markdown normalization for video-centric polished releases."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path

from archive_common import sha256_file
from export_policy import assert_public, sanitize_value
from source_snapshot import create_snapshot

DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*-\s*")
TRAILING_ID_RE = re.compile(r"\s*\[[0-9A-Za-z_-]+\]\s*$")
BILI_PART_RE = re.compile(r"^(BV[0-9A-Za-z]+)_p(\d+)$")


def _public_metadata(value):
    """Sanitize structured strings before they reach Markdown, SQL or CSV."""
    if isinstance(value, str):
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
    vid = canonical_video_id(video_id)
    if group.startswith("bili_"):
        return f"https://www.bilibili.com/video/{vid}"
    if group.startswith("yt_"):
        return f"https://www.youtube.com/watch?v={vid}"
    return ""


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


def load_video_catalog_map(
    repo_root: Path, groups: list[str]
) -> dict[tuple[str, str], dict]:
    """Load video-level metadata from catalog/videos_*.csv with asr_*.csv fallback."""
    mapping: dict[tuple[str, str], dict] = {}
    for grp in groups:
        videos_csv = repo_root / "catalog" / f"videos_{grp}.csv"
        if videos_csv.is_file():
            with videos_csv.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    row = {key: _public_metadata(value) for key, value in row.items()}
                    vid = canonical_video_id(str(row.get("video_id") or ""))
                    if not vid:
                        continue
                    raw_dur = row.get("duration_sec")
                    dur = float(raw_dur) if raw_dur not in (None, "") else None
                    mapping[(grp, vid)] = {
                        "video_id": vid,
                        "upload_date": str(row.get("upload_date") or "")[:10],
                        "title": str(row.get("title") or "").strip(),
                        "duration_sec": dur,
                        "source_url": str(row.get("source_url") or "").strip()
                        or make_source_url(grp, vid),
                    }

        asr_csv = repo_root / "catalog" / f"asr_{grp}.csv"
        if asr_csv.is_file():
            asr_agg: dict[str, dict] = {}
            with asr_csv.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    row = {key: _public_metadata(value) for key, value in row.items()}
                    vid = canonical_video_id(str(row.get("video_id") or ""))
                    if not vid or (grp, vid) in mapping:
                        continue
                    raw_dur = row.get("duration_sec")
                    dur = float(raw_dur) if raw_dur not in (None, "") else None
                    entry = asr_agg.get(vid)
                    if entry is None:
                        asr_agg[vid] = {
                            "video_id": vid,
                            "upload_date": str(row.get("upload_date") or "")[:10],
                            "title": clean_heading_title(row.get("title"), vid),
                            "duration_sec": dur,
                            "source_url": make_source_url(grp, vid),
                        }
                    else:
                        if dur is not None:
                            entry["duration_sec"] = (entry["duration_sec"] or 0.0) + dur
                        row_date = str(row.get("upload_date") or "")[:10]
                        if row_date and (not entry["upload_date"] or row_date < entry["upload_date"]):
                            entry["upload_date"] = row_date
            for vid, entry in asr_agg.items():
                mapping[(grp, vid)] = entry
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
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        try:
            sql = f"""
                SELECT
                    source_group,
                    video_id,
                    publish_date,
                    title,
                    part_count,
                    status,
                    model_id,
                    input_chars,
                    output_chars,
                    output_path,
                    output_sha256,
                    updated_at
                FROM videos
                WHERE source_group IN ({placeholders})
                ORDER BY source_group ASC, publish_date ASC, video_id ASC
            """
            for rec in conn.execute(sql, list(groups)):
                row = dict(rec)
                if row["status"] != "completed":
                    if not strict:
                        continue
                    raise RuntimeError(
                        f"Unfinished video in polish state.db: group={row['source_group']} "
                        f"video_id={row['video_id']} status={row['status']}"
                    )
                if not row.get("output_path"):
                    if not strict:
                        continue
                    raise RuntimeError(
                        f"Missing output_path in polish state.db for {row['source_group']}/{row['video_id']}"
                    )
                rows.append(row)
        finally:
            conn.rollback()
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
):
    # The lock is honored for discovery through readback. Merely supplying a lock
    # does not prove that upstream writers participate in its protocol.
    with lock if lock is not None else nullcontext():
        return _prepare_polished(polish_root, repo_root, groups, out_dir, strict=strict)


def _prepare_polished(
    polish_root: Path,
    repo_root: Path,
    groups: list[str],
    out_dir: Path,
    *,
    strict: bool = True,
):
    state_db = polish_root / ".data/state.db"
    state_rows, before_db_digest = query_polish_state(state_db, groups, strict=strict)
    if not state_rows and strict:
        raise RuntimeError(f"No completed videos found in {state_db} for {groups}")

    def discover_raw_outputs() -> dict[str, Path]:
        mapping: dict[str, Path] = {}
        for row in state_rows:
            grp = row["source_group"]
            fname = Path(str(row["output_path"])).name
            arc_key = f"data/polished_raw/{grp}/{fname}"
            src = (polish_root / str(row["output_path"])).resolve()
            if not src.is_file():
                if not strict:
                    continue
                raise FileNotFoundError(
                    f"Missing polished output file for {grp}/{row['video_id']}: {row['output_path']}"
                )
            mapping[arc_key] = src
        return mapping

    def discover_inputs():
        catalog_files: dict[str, Path] = {}
        for g in groups:
            for prefix in ("videos", "asr"):
                csv_path = repo_root / "catalog" / f"{prefix}_{g}.csv"
                if csv_path.is_file():
                    catalog_files[f"catalog/{prefix}_{g}.txt"] = csv_path
        return {**discover_raw_outputs(), **catalog_files}

    snapshot = create_snapshot({"polished_state": state_db}, discover_inputs, out_dir / "inputs")
    for group in groups:
        for prefix in ("videos", "asr"):
            frozen_catalog = snapshot.files.get(f"catalog/{prefix}_{group}.txt")
            if frozen_catalog:
                shutil.copy2(frozen_catalog, frozen_catalog.with_suffix(".csv"))
    video_catalog = load_video_catalog_map(out_dir / "inputs/files", groups)
    _, after_db_digest = query_polish_state(state_db, groups, strict=strict)
    if after_db_digest != before_db_digest:
        raise RuntimeError("Polish state.db changed during snapshot")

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
        if raw_key not in snapshot.files:
            continue
        raw_body = snapshot.files[raw_key].read_text(encoding="utf-8")

        meta = video_catalog.get((grp, vid)) or {}
        heading_title = clean_heading_title(meta.get("title"), str(row.get("title") or vid))
        upload_date = (
            str(meta.get("upload_date") or "").strip()
            or str(row.get("publish_date") or "")[:10]
        )
        raw_dur = meta.get("duration_sec")
        dur_val = round(float(raw_dur), 2) if raw_dur not in (None, "") else None
        src_url = (
            str(meta.get("source_url") or "").strip()
            or make_source_url(grp, vid)
        )

        if base_name.lower().endswith(".md"):
            md_name = base_name
        elif base_name.lower().endswith(".txt"):
            md_name = f"{base_name[:-4]}.md"
        else:
            md_name = f"{base_name}.md"
        md_arc = f"data/polished/{grp}/{md_name}"
        if md_arc in rendered_files:
            raise ValueError(f"Duplicate rendered markdown path: {md_arc}")

        md_text = render_markdown_document(heading_title, raw_body)
        assert_public(md_text, f"markdown:{md_arc}")
        md_dest = rendered_root / md_arc
        md_dest.parent.mkdir(parents=True, exist_ok=True)
        with md_dest.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(md_text)

        out_bytes = md_dest.stat().st_size
        out_sha = sha256_file(md_dest)
        out_chars = len(md_text.strip())
        rendered_files[md_arc] = md_dest
        group_entries[grp].append((md_dest, md_arc))

        db_rows.append(
            {
                "source_group": grp,
                "video_id": vid,
                "upload_date": upload_date or None,
                "title": heading_title,
                "source_url": src_url or None,
                "duration_sec": dur_val,
                "part_count": int(row["part_count"]),
                "polished_md_path": md_arc,
                "status": row["status"],
                "model_id": row.get("model_id") or None,
                "input_chars": int(row["input_chars"]),
                "output_chars": out_chars,
                "output_bytes": out_bytes,
                "output_sha256": out_sha,
                "updated_at": row.get("updated_at") or None,
            }
        )

    db_rows.sort(
        key=lambda r: (
            r["source_group"],
            r.get("upload_date") or "",
            r["polished_md_path"],
            r["video_id"],
        )
    )

    metadata = dict(snapshot.metadata)
    inventory = metadata.pop("files", {})
    metadata["file_count"] = len(inventory)
    metadata["file_inventory_sha256"] = hashlib.sha256(
        json.dumps(inventory, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return db_rows, rendered_files, group_entries, metadata
