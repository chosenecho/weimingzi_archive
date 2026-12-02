"""Shared fixed-input preparation and Markdown rendering for polished releases."""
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
            return json.dumps(sanitize_value(parsed, "polished metadata"),
                              ensure_ascii=False, sort_keys=True)
    return value


def make_source_url(group: str, video_id: str) -> str:
    if group.startswith("bili_"):
        m = BILI_PART_RE.match(video_id)
        if m:
            return f"https://www.bilibili.com/video/{m.group(1)}?p={m.group(2)}"
        return f"https://www.bilibili.com/video/{video_id}"
    if group.startswith("yt_"):
        return f"https://www.youtube.com/watch?v={video_id}"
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
    return f"# {title}\n\n{body}\n"


def load_asr_catalog_map(
    repo_root: Path, groups: list[str]
) -> dict[tuple[str, str], list[dict]]:
    mapping: dict[tuple[str, str], list[dict]] = {}
    for grp in groups:
        csv_path = repo_root / "catalog" / f"asr_{grp}.csv"
        if not csv_path.is_file():
            continue
        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                row = {key: _public_metadata(value) for key, value in row.items()}
                txt_rel = (row.get("txt_rel_path") or "").replace("\\", "/")
                if not txt_rel:
                    continue
                fname = Path(txt_rel).name
                mapping.setdefault((grp, fname), []).append(row)
    return mapping


def query_polish_state(state_db: Path, groups: list[str], *, strict=True) -> tuple[list[dict], str]:
    """Read summary metadata from upstream state.db in a single consistent snapshot."""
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
                    d.id,
                    d.source_group,
                    d.file_name,
                    d.video_id,
                    d.publish_date,
                    d.title,
                    d.char_count,
                    d.status,
                    d.flow_id,
                    d.output_path,
                    d.updated_at,
                    j.model_id,
                    COALESCE(j.total_chunks, 0) AS total_chunks,
                    COALESCE(j.completed_chunks, 0) AS completed_chunks,
                    a.status AS audit_status,
                    COALESCE(a.finding_count, 0) AS audit_findings,
                    COALESCE(a.high_count, 0) AS audit_high,
                    COALESCE(a.medium_count, 0) AS audit_medium,
                    COALESCE(a.low_count, 0) AS audit_low,
                    r.status AS revision_status,
                    COALESCE(r.applied_count, 0) AS revision_applied,
                    COALESCE(r.skipped_count, 0) AS revision_skipped,
                    COALESCE(r.failed_count, 0) AS revision_failed
                FROM documents d
                LEFT JOIN jobs j ON d.job_id = j.id
                LEFT JOIN audits a ON a.id = (
                    SELECT MAX(id) FROM audits WHERE job_id = d.job_id
                )
                LEFT JOIN revisions r ON r.id = (
                    SELECT MAX(id) FROM revisions WHERE job_id = d.job_id
                )
                WHERE d.source_group IN ({placeholders})
                ORDER BY d.source_group ASC, d.file_name ASC, d.id ASC
            """
            for rec in conn.execute(sql, list(groups)):
                row = dict(rec)
                if row["status"] not in ("completed", "completed_with_failures"):
                    if not strict:
                        continue
                    raise RuntimeError(
                        f"Unfinished document in polish state.db: id={row['id']} "
                        f"group={row['source_group']} status={row['status']}"
                    )
                if not row.get("output_path"):
                    if not strict:
                        continue
                    raise RuntimeError(
                        f"Missing output_path in polish state.db for doc id={row['id']}"
                    )
                rows.append(row)
        finally:
            conn.rollback()
    digest = hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return rows, digest


def prepare_polished(polish_root: Path, repo_root: Path, groups: list[str], out_dir: Path, *, lock=None, strict=True):
    # The lock is honored for discovery through readback. Merely supplying a lock
    # does not prove that upstream writers participate in its protocol.
    with lock if lock is not None else nullcontext():
        return _prepare_polished(polish_root, repo_root, groups, out_dir, strict=strict)


def _prepare_polished(polish_root: Path, repo_root: Path, groups: list[str], out_dir: Path, *, strict=True):
    state_db = polish_root / ".data/state.db"
    state_rows, before_db_digest = query_polish_state(state_db, groups, strict=strict)
    if not state_rows and strict:
        raise RuntimeError(f"No completed documents found in {state_db} for {groups}")

    def discover_raw_outputs() -> dict[str, Path]:
        mapping: dict[str, Path] = {}
        for row in state_rows:
            grp = row["source_group"]
            fname = row["file_name"]
            arc_key = f"data/polished_raw/{grp}/{fname}"
            src = (polish_root / str(row["output_path"])).resolve()
            if not src.is_file():
                if not strict:
                    continue
                raise FileNotFoundError(
                    f"Missing polished output file for doc id={row['id']}: {row['output_path']}"
                )
            mapping[arc_key] = src
        return mapping

    def discover_inputs():
        catalog_files = {f"catalog/asr_{g}.txt": repo_root / "catalog" / f"asr_{g}.csv"
                         for g in groups if (repo_root / "catalog" / f"asr_{g}.csv").is_file()}
        return {**discover_raw_outputs(), **catalog_files}
    snapshot = create_snapshot({"polished_state": state_db}, discover_inputs, out_dir / "inputs")
    for group in groups:
        frozen_catalog = snapshot.files.get(f"catalog/asr_{group}.txt")
        if frozen_catalog:
            shutil.copy2(frozen_catalog, frozen_catalog.with_suffix(".csv"))
    asr_catalog = load_asr_catalog_map(out_dir / "inputs/files", groups)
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
        fname = row["file_name"]
        raw_key = f"data/polished_raw/{grp}/{fname}"
        if raw_key not in snapshot.files:
            continue
        raw_body = snapshot.files[raw_key].read_text(encoding="utf-8")

        asr_matches = asr_catalog.get((grp, fname))
        if asr_matches:
            # All shared entries for a single output file share the clean title stem
            heading_title = clean_heading_title(
                asr_matches[0].get("title"), row["title"]
            )
            entries_for_doc = asr_matches
        else:
            vid = (row.get("video_id") or "").strip()
            if not vid:
                raise RuntimeError(
                    f"Cannot resolve video_id for doc id={row['id']} ({grp}/{fname}): "
                    "not found in catalog/asr_*.csv and documents.video_id is NULL"
                )
            heading_title = clean_heading_title(None, row["title"])
            entries_for_doc = [
                {
                    "video_id": vid,
                    "upload_date": (row.get("publish_date") or "")[:10],
                    "title": heading_title,
                    "duration_sec": "",
                    "source_url": make_source_url(grp, vid),
                    "txt_rel_path": f"data/transcripts/{grp}/{fname}",
                }
            ]

        base_name = Path(fname).name
        md_stem = base_name[:-4] if base_name.lower().endswith(".txt") else base_name
        md_name = f"{md_stem}.md"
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

        for entry in entries_for_doc:
            vid = str(entry["video_id"]).strip()
            upload_date = (
                str(entry.get("upload_date") or "").strip()
                or str(row.get("publish_date") or "")[:10]
            )
            row_title = clean_heading_title(entry.get("title"), heading_title)
            raw_dur = entry.get("duration_sec")
            dur_val = (
                float(raw_dur) if raw_dur not in (None, "") else None
            )
            src_url = (
                str(entry.get("source_url") or "").strip()
                or make_source_url(grp, vid)
            )
            src_txt_rel = (
                str(entry.get("txt_rel_path") or "").replace("\\", "/").strip()
                or f"data/transcripts/{grp}/{fname}"
            )
            db_rows.append(
                {
                    "source_group": grp,
                    "video_id": vid,
                    "upload_date": upload_date or None,
                    "title": row_title,
                    "source_url": src_url or None,
                    "duration_sec": dur_val,
                    "source_txt_path": src_txt_rel,
                    "polished_md_path": md_arc,
                    "flow_id": row.get("flow_id") or "asr-polish",
                    "status": row["status"],
                    "model_id": row.get("model_id") or None,
                    "input_chars": int(row["char_count"]),
                    "output_chars": out_chars,
                    "output_bytes": out_bytes,
                    "output_sha256": out_sha,
                    "total_chunks": int(row["total_chunks"]),
                    "completed_chunks": int(row["completed_chunks"]),
                    "audit_status": row.get("audit_status"),
                    "audit_findings": int(row["audit_findings"]),
                    "audit_high": int(row["audit_high"]),
                    "audit_medium": int(row["audit_medium"]),
                    "audit_low": int(row["audit_low"]),
                    "revision_status": row.get("revision_status"),
                    "revision_applied": int(row["revision_applied"]),
                    "revision_skipped": int(row["revision_skipped"]),
                    "revision_failed": int(row["revision_failed"]),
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
    metadata["file_inventory_sha256"] = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode("utf-8")).hexdigest()
    return db_rows, rendered_files, group_entries, metadata
