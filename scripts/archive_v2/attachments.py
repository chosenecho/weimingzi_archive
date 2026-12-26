"""Index attachment contents and associate them with their upstream owners."""

from __future__ import annotations

import json
import math
from pathlib import PurePosixPath
import re
import sqlite3
from xml.etree import ElementTree

from .store import ArchiveStore, canonical_json


def _subtitle(store, row):
    from .extract import _text, subtitle_text

    return subtitle_text(_text(store, row), row["format"])


def _candidates(row):
    """Yield exact companion paths, most specific first."""
    path = PurePosixPath(row["relpath"])
    role = row["role"]
    if role == "profile_image":
        yield "profile/profile.json", "profile", ""
    elif role == "inline_image":
        owner = path.parent.parent
        kind = {"articles": "article", "dynamics": "dynamic"}.get(owner.parent.name)
        if kind:
            yield str(owner / (kind + ".json")), kind, ""
    else:
        stem = path.name[: -len(".danmaku.xml")] if role == "danmaku" else path.stem
        yield str(path.with_name(stem + ".info.json")), "video", ""
        if role == "subtitle":
            base, _, lang = stem.rpartition(".")
            if base and lang:
                yield str(path.with_name(base + ".info.json")), "video", lang


def _owner(store, connection, row):
    from .extract import _load_json

    path = PurePosixPath(row["relpath"])
    for companion, kind, lang in _candidates(row):
        # Prefer metadata available when this version first arrived. If none
        # existed, use the first later match, even if a name is reused later.
        versions = connection.execute(
            """
            WITH first_seen AS (
              SELECT min(d.sequence) AS arrival FROM file_seen s
              JOIN deliveries d ON d.id=s.delivery_id WHERE s.file_version_id=?
            )
            SELECT r.item_key, f.sha256, f.size
            FROM file_versions f JOIN records r ON r.file_version_id=f.id
            JOIN file_seen s ON s.file_version_id=f.id
            JOIN deliveries d ON d.id=s.delivery_id CROSS JOIN first_seen
            WHERE f.platform=? AND f.target_id=? AND f.relpath=? AND r.kind=?
            ORDER BY d.sequence > arrival, abs(d.sequence - arrival)
            """,
            (row["id"], row["platform"], row["target_id"], companion, kind),
        )
        for version in versions:
            if kind != "profile":
                return kind, version["item_key"], lang, ""
            profile = _load_json(store, version)
            for label in ("avatar", "banner"):
                if isinstance(profile, dict) and profile.get(label + "_relpath") == str(
                    path
                ):
                    return kind, version["item_key"], "", label
    if row["role"] == "profile_image":
        return "profile", "", "", ""
    if row["role"] == "inline_image":
        folder = path.parent.parent
        if folder.parent.name == "articles":
            match = re.search(r"\[cv(\d+)\]$", folder.name)
            return "article", match[1] if match else "", "", ""
        if folder.parent.name == "dynamics":
            match = re.fullmatch(r"\d{4}-\d{2}-\d{2} - (.+)", folder.name)
            return "dynamic", match[1] if match else "", "", ""
        return "", "", "", ""
    stem = path.name[: -len(".danmaku.xml")] if row["role"] == "danmaku" else path.stem
    lang = ""
    if row["role"] == "subtitle" and not stem.endswith("]") and "." in stem:
        stem, _, lang = stem.rpartition(".")
    match = re.search(r"\[([^\[\]]+)\]$", stem)
    return "video", match[1] if match else "", lang, ""


def _link(store, connection, row):
    kind, key, lang, label = _owner(store, connection, row)
    if (key, lang) != (row["item_key"], row["language"]):
        connection.execute(
            "UPDATE file_versions SET item_key=?, language=? WHERE id=?",
            (key, lang, row["id"]),
        )
    if row["role"] == "subtitle":
        return {"video_id": key, "language": lang}
    if row["role"] == "danmaku":
        return {"video_id": key}
    image_kind = (
        label
        or {"image": "cover", "profile_image": "profile", "inline_image": "inline"}[
            row["role"]
        ]
    )
    return {"owner_kind": kind, "owner_id": key, "image_kind": image_kind}


def _danmaku(store, row):
    entries = []
    try:
        with store.blob_path(row["sha256"]).open("rb") as stream:
            for _, node in ElementTree.iterparse(stream):
                if node.tag == "d":
                    text = "".join(node.itertext())
                    try:
                        seconds = float(node.get("p", "").partition(",")[0])
                    except ValueError:
                        seconds = None
                    if seconds is not None and not math.isfinite(seconds):
                        seconds = None
                    entries.append({"seconds": seconds, "text": text})
                    node.clear()
    except (ElementTree.ParseError, LookupError) as exc:
        raise ValueError("Invalid danmaku XML") from exc
    return entries


def extract_attachment(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row
):
    path = row["relpath"]
    if row["role"] in {"inline_image", "profile_image", "image"} and not row["size"]:
        return
    payload = {
        "relpath": path,
        "format": row["format"],
        **_link(store, connection, row),
    }
    kind = row["role"]
    if kind == "subtitle":
        body = _subtitle(store, row)
        if not body:
            return
        payload["text"] = body
    elif kind == "danmaku":
        entries = _danmaku(store, row)
        payload["entries"] = entries
        body = "\n".join(entry["text"] for entry in entries)
    else:
        kind = "image"
        body = ""
    store.add_record(
        connection,
        row=row,
        kind=kind,
        item_key=path,
        title=PurePosixPath(path).name,
        body=body,
        payload=payload,
        method=f"archive-v2/{kind}-{row['format']}",
    )


def refresh_attachments(
    store: ArchiveStore, connection: sqlite3.Connection, delivery_id: int
):
    """Refresh historical links without parsing tracks or changing FTS identities."""
    changed = {
        (r["platform"], r["target_id"], r["relpath"])
        for r in connection.execute(
            """
            SELECT f.platform,f.target_id,f.relpath FROM file_seen s
            JOIN file_versions f ON f.id=s.file_version_id
            JOIN records r ON r.file_version_id=f.id
            WHERE s.delivery_id=? AND r.kind IN ('video','profile','article','dynamic')
            """,
            (delivery_id,),
        )
    }
    if not changed:
        return
    for row in connection.execute(
        """
        SELECT f.* FROM file_versions f
        WHERE f.role IN ('image','profile_image','inline_image','subtitle','danmaku')
          AND EXISTS (SELECT 1 FROM file_seen s WHERE s.file_version_id=f.id AND s.delivery_id<>?)
        """,
        (delivery_id,),
    ):
        if not any(
            (row["platform"], row["target_id"], path) in changed
            for path, _, _ in _candidates(row)
        ):
            continue
        link = _link(store, connection, row)
        for record in connection.execute(
            "SELECT id,payload_json FROM records WHERE file_version_id=?", (row["id"],)
        ):
            payload = json.loads(record["payload_json"])
            if any(payload.get(k) != v for k, v in link.items()):
                connection.execute(
                    "UPDATE records SET payload_json=? WHERE id=?",
                    (canonical_json(payload | link), record["id"]),
                )
