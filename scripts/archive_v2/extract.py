"""Extract queryable records without replacing the delivered files."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from html import unescape
from pathlib import Path, PurePosixPath
import json
import re
import sqlite3
from typing import Any, Iterable

from .store import ArchiveStore, ArchiveV2Error, canonical_json


UTC8 = timezone(timedelta(hours=8))
HTML_TAG = re.compile(r"<[^>]+>")
ASS_OVERRIDE = re.compile(r"\{[^}]*\}")


def _load_json(store: ArchiveStore, row: sqlite3.Row) -> Any | None:
    if row["size"] == 0:
        return None
    try:
        value = json.loads(
            store.blob_path(row["sha256"]).read_bytes().decode("utf-8-sig")
        )
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value


def _text(store: ArchiveStore, row: sqlite3.Row) -> str:
    raw = store.blob_path(row["sha256"]).read_bytes()
    if not raw:
        return ""
    return raw.decode("utf-8-sig", errors="replace").replace("\x00", "")


def _string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    return ""


def _integer(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> str:
    text = _string(value)
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _platform_time(value: Any) -> str:
    number = _integer(value)
    if number is None or number <= 0:
        return ""
    try:
        return datetime.fromtimestamp(number, UTC8).isoformat()
    except (OverflowError, OSError, ValueError):
        return _string(value)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _compact_lines(values: Iterable[str]) -> str:
    result: list[str] = []
    for value in values:
        line = value.strip()
        if line and (not result or result[-1] != line):
            result.append(line)
    return "\n".join(result)


def video_identity(data):
    """Resolve a Bilibili comment section without changing the video/part key."""
    aid = _string(data.get("aid")).strip()
    if not (aid.isascii() and aid.isdigit() and aid.strip("0")):
        aid = ""
    alphabet = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"
    for field in ("bvid", "id", "display_id"):
        match = re.fullmatch(r"(BV1[A-Za-z0-9]{9})(?:_p[0-9]+)?", _string(data.get(field)))
        if not match:
            continue
        bv = match[1]
        if not aid:
            # Same BV digit permutation as biliyt/bilibili/identifiers.py.
            number = 0
            try:
                for i in (9, 7, 5, 6, 4, 8, 3, 10, 11):
                    number = number * 58 + alphabet.index(bv[i])
            except ValueError:
                continue
            aid = str((number & 2251799813685247) ^ 23442827791579)
        return aid, bv
    return aid, ""


def article_id(data):
    return _string(data.get("cv_id") or _dict(data.get("meta")).get("id")).removeprefix("cv")


def extract_video(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> str:
    if not isinstance(value, dict):
        return ""
    object_type = _string(value.get("_type"))
    key = (
        _string(value.get("id"))
        or _string(value.get("display_id"))
    )
    if object_type in {"playlist", "multi_video"} or value.get("entries") is not None:
        if not key:
            return ""
        store.add_record(
            connection,
            row=row,
            kind="playlist",
            item_key=key,
            title=_string(value.get("title")),
            body=_string(value.get("description")),
            source_url=_string(value.get("webpage_url")),
            payload={
                "id": key,
                "title": _string(value.get("title")),
                "entry_count": _integer(value.get("playlist_count", value.get("n_entries"))),
            },
            method="archive-v2/video-json",
        )
        return key
    if not key:
        return ""
    fields = """
        _type _version epoch extractor_key fulltitle alt_title webpage_url_domain
        webpage_url_basename uploader_url channel channel_id channel_url channel_follower_count
        channel_is_verified release_date modified_date release_timestamp modified_timestamp
        created duration_string start_time end_time dislike_count concurrent_view_count
        categories language license age_limit is_live was_live playlist playlist_title
        n_entries series season episode season_number episode_number chapters thumbnail
        format_id format format_note ext container protocol resolution audio_ext video_ext
        dynamic_range quality preference source_preference language_preference width height
        fps vcodec acodec audio_channels asr tbr vbr abr filesize filesize_approx
        _old_archive_ids playlist_uploader playlist_uploader_id playlist_channel
        playlist_channel_id playlist_webpage_url track album artist artists release_year
        heatmap aspect_ratio available_at has_drm media_type playable_in_embed
    """.split()
    payload = {
        **{field: value[field] for field in fields if field in value},
        "id": key,
        "display_id": _string(value.get("display_id")),
        "bvid": _string(value.get("bvid")),
        "aid": video_identity(value)[0] if row["platform"] == "bilibili" else _string(value.get("aid")),
        "cid": _string(value.get("cid")),
        "title": _string(value.get("title") or value.get("fulltitle")),
        "description": _string(value.get("description")),
        "uploader": _string(value.get("uploader") or value.get("channel")),
        "uploader_id": _string(value.get("uploader_id") or value.get("channel_id")),
        "upload_date": _string(value.get("upload_date")),
        "timestamp": value.get("timestamp"),
        "duration": value.get("duration"),
        "webpage_url": _string(value.get("webpage_url")),
        "view_count": value.get("view_count"),
        "like_count": value.get("like_count"),
        "comment_count": value.get("comment_count"),
        "repost_count": value.get("repost_count"),
        "availability": _string(value.get("availability")),
        "live_status": _string(value.get("live_status")),
        "tags": value.get("tags") if isinstance(value.get("tags"), list) else [],
        "playlist_id": _string(value.get("playlist_id")),
        "playlist_index": value.get("playlist_index"),
        "playlist_count": value.get("playlist_count"),
        "extractor": _string(value.get("extractor_key") or value.get("extractor")),
    }
    store.add_record(
        connection,
        row=row,
        kind="video",
        item_key=key,
        title=payload["title"],
        body=payload["description"],
        source_url=payload["webpage_url"],
        published_at=_date(payload["upload_date"]) or _platform_time(payload["timestamp"]),
        payload=payload,
        method="archive-v2/video-json",
    )
    return key


def _json_role(row: sqlite3.Row) -> str:
    name = PurePosixPath(row["relpath"]).name.lower()
    if name == "profile.json":
        return "profile"
    if name == "collections.json":
        return "collections"
    if name == "dynamic.json":
        return "dynamic"
    if name == "article.json":
        return "article"
    if name.startswith("fav_") and name.endswith(".json"):
        return "favorite"
    return row["role"]


def subtitle_text(text: str, file_format: str) -> str:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    if file_format in {"srt", "vtt"}:
        vtt = file_format == "vtt" or text.startswith("WEBVTT")
        stamp = r"(?:\d{2,}:)?\d{2}:\d{2}[,.]\d{3}"
        cue = re.compile(rf"{stamp}\s*-->\s*{stamp}")
        for block in re.split(r"\n[ \t]*\n", text):
            parts = [line.strip() for line in block.strip().splitlines()]
            if not parts:
                continue
            if vtt and parts[0].startswith("WEBVTT"):
                parts.pop(0)
                while parts and parts[0].startswith(("Kind:", "Language:", "X-TIMESTAMP-MAP=")):
                    parts.pop(0)
            if not parts or (vtt and re.match(r"^(NOTE|STYLE|REGION)(?:\s|$)", parts[0])):
                continue
            if len(parts) > 1 and (vtt or parts[0].isdigit()) and cue.match(parts[1]):
                parts.pop(0)
            for line in parts:
                if not cue.match(line):
                    lines.append(unescape(HTML_TAG.sub("", line)))
    elif file_format in {"ass", "ssa"}:
        in_events = False
        columns = 10
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("["):
                in_events = stripped.lower() == "[events]"
                continue
            if in_events and stripped.lower().startswith("format:"):
                columns = len(stripped.partition(":")[2].split(","))
            if in_events and stripped.lower().startswith("dialogue:"):
                _, _, body = stripped.partition(":")
                fields = body.split(",", columns - 1)
                if len(fields) == columns:
                    lines.append(ASS_OVERRIDE.sub("", fields[-1]).replace(r"\N", "\n"))
    elif file_format == "lrc":
        lines = [
            re.sub(r"\[[^\]]+\]", "", line)
            for line in text.splitlines()
            if not re.match(r"^\[(?:ar|al|ti|by|offset|re|ve):", line, re.I)
        ]
    elif file_format == "json3":
        for event in _list(_dict(json.loads(text)).get("events")):
            lines.append("".join(_string(_dict(seg).get("utf8"))
                                 for seg in _list(_dict(event).get("segs"))))
    elif file_format in {"ttml", "srv1", "srv2", "srv3"}:
        from xml.etree import ElementTree

        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError as exc:
            raise ValueError("Invalid subtitle XML") from exc
        lines = ["".join(node.itertext()) for node in root.iter()
                 if node.tag.split("}")[-1] in {"p", "text"}]
    return _compact_lines(lines)


def _adjacent_carrier(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row
) -> tuple[str, str, str, int | None, str]:
    """Resolve companions as of first delivery, including unchanged delta files."""
    path = PurePosixPath(row["relpath"])
    if path.name.lower() == "comments.json" and path.parent.parent.name in {"articles", "dynamics"}:
        kind = path.parent.parent.name[:-1]
        companion = path.with_name(kind + ".json")
    elif path.name.lower().endswith(".comments.json"):
        kind = "video"
        companion = path.with_name(path.name[:-len(".comments.json")] + ".info.json")
    else:
        return "", "", "", None, ""
    version = connection.execute(
        """
        SELECT fv.sha256,fv.size FROM file_versions fv
        JOIN file_seen fs ON fs.file_version_id=fv.id
        JOIN deliveries d ON d.id=fs.delivery_id
        WHERE fv.platform=? AND fv.target_id=? AND fv.relpath=?
          AND d.sequence <= (
            SELECT min(first.sequence) FROM file_seen seen
            JOIN deliveries first ON first.id=seen.delivery_id
            WHERE seen.file_version_id=?
          )
        ORDER BY d.sequence DESC, fv.id DESC LIMIT 1
        """,
        (row["platform"], row["target_id"], companion.as_posix(), row["id"]),
    ).fetchone()
    data = _dict(_load_json(store, version)) if version else {}
    if kind == "dynamic":
        basic = _dict(data.get("basic"))
        key = _string(data.get("id_str"))
        return (
            kind, f"动态 {key}" if key else "",
            f"https://t.bilibili.com/{key}" if key else "",
            _integer(basic.get("comment_type")) or 17,
            _string(basic.get("comment_id_str")) or key,
        )
    if kind == "article":
        key = article_id(data)
        return (
            kind, _string(_dict(data.get("meta")).get("title")),
            f"https://www.bilibili.com/read/cv{key}" if key else "", 12, key,
        )
    if not data:
        return "video", "", "", 1, ""
    aid, bv = video_identity(data)
    url = _string(data.get("webpage_url")) or (f"https://www.bilibili.com/video/{bv}" if bv else "")
    return kind, _string(data.get("title")), url, 1, aid


def _normal_carrier(value: Any) -> str:
    text = _string(value).lower().strip()
    return {
        "videos": "video",
        "articles": "article",
        "dynamics": "dynamic",
    }.get(text, text)


def _comment_groups(value: Any) -> list[tuple[str, list[Any]]]:
    if isinstance(value, list):
        return [("legacy-array", value)]
    if not isinstance(value, dict):
        return []
    groups: list[tuple[str, list[Any]]] = []
    for name in ("pinned", "up_replied", "top"):
        items = value.get(name)
        if isinstance(items, list):
            groups.append((name, items))
    return groups


def _walk_comments(
    items: Iterable[Any],
    *,
    labels: tuple[str, ...],
    root_rpid: str = "",
    parent_rpid: str = "",
) -> Iterable[tuple[str, str, str, dict[str, Any], set[str]]]:
    for value in items:
        if not isinstance(value, dict):
            continue
        rpid = _string(value.get("rpid_str")) or _string(value.get("rpid"))
        if not rpid:
            continue
        root = _string(value.get("root_str") or value.get("root") or value.get("root_rpid"))
        parent = _string(value.get("parent_str") or value.get("parent") or value.get("parent_rpid"))
        current_root = root if root and root != "0" else root_rpid or rpid
        current_parent = parent if parent and parent != "0" else parent_rpid
        yield rpid, current_root, current_parent, value, set(labels)
        replies = value.get("replies")
        if isinstance(replies, list):
            yield from _walk_comments(
                replies,
                labels=labels,
                root_rpid=current_root,
                parent_rpid=rpid,
            )


def author_id(item):
    return _string(item.get("mid_str") or _dict(item.get("member")).get("mid")
                   or item.get("mid") or item.get("author_mid"))


def extract_comments(
    store: ArchiveStore,
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    value: Any,
    *,
    target_uid: str | None,
) -> int:
    if not isinstance(value, (dict, list)):
        return 0
    bundle = _dict(value)
    carrier_kind = _normal_carrier(bundle.get("carrier_kind"))
    carrier_title = _string(bundle.get("carrier_title"))
    source_url = _string(bundle.get("source_url"))
    oid = _string(bundle.get("oid_str") or bundle.get("oid"))
    rtype = _integer(bundle.get("type", bundle.get("rtype")))
    inferred: dict[str, str] = {}
    path = PurePosixPath(row["relpath"])
    if path.parent.name == "comments":
        match = re.fullmatch(r"(\d+)-(.+)\.json", path.name, re.I)
        if match and rtype is None:
            rtype = int(match.group(1))
            inferred["type"] = "filename"
        if match and not oid:
            oid = match.group(2)
            inferred["oid"] = "filename"
    groups = _comment_groups(value)
    # Older arrays may carry the thread identity only on the replies.
    if not oid or rtype is None:
        for _, items in groups:
            for item in items:
                if not isinstance(item, dict):
                    continue
                if not oid and _string(item.get("oid_str") or item.get("oid")):
                    oid = _string(item.get("oid_str") or item.get("oid"))
                    inferred["oid"] = "comment"
                if rtype is None:
                    rtype = _integer(item.get("type", item.get("rtype")))
                    if rtype is not None:
                        inferred["type"] = "comment"
                if oid and rtype is not None:
                    break
    if not all((carrier_kind, carrier_title, source_url, oid)) or rtype is None:
        kind, title, url, adjacent_type, adjacent_oid = _adjacent_carrier(store, connection, row)
        if not carrier_kind and kind:
            carrier_kind = kind
            inferred["carrier_kind"] = (
                "adjacent-json" if kind == "video" and (url or title or adjacent_oid) else "path"
            )
        if not carrier_title and title:
            carrier_title = title
            inferred["carrier_title"] = "adjacent-json"
        if not source_url and url:
            source_url = url
            inferred["source_url"] = "adjacent-json"
        if rtype is None and adjacent_type is not None:
            rtype = adjacent_type
            inferred["type"] = "adjacent-json" if adjacent_oid else "path"
        if not oid and adjacent_oid:
            oid = adjacent_oid
            inferred["oid"] = "adjacent-json"
    if rtype is None:
        rtype = -1
    if not carrier_kind:
        carrier_kind = {1: "video", 12: "article", 11: "dynamic", 17: "dynamic"}.get(rtype, "")
        if carrier_kind:
            inferred["carrier_kind"] = "comment-type"
    explicit_uid = _string(bundle.get("up_uid"))
    up_uid = explicit_uid or target_uid or ""
    if not explicit_uid and target_uid:
        inferred["up_uid"] = "target"

    # A comment can occur in more than one selected group. Merge those group
    # labels inside one delivered package while retaining the richest payload.
    combined: dict[str, dict[str, Any]] = {}
    for group, items in groups:
        for rpid, root, parent, item, labels in _walk_comments(
            items, labels=(group,)
        ):
            existing = combined.get(rpid)
            if existing is None:
                combined[rpid] = {
                    "root": root,
                    "parent": parent,
                    "item": item,
                    "labels": labels,
                }
            else:
                existing["labels"].update(labels)
                if len(canonical_json(item)) > len(
                    canonical_json(existing["item"])
                ):
                    existing["item"] = item
                existing["root"] = existing["root"] or root
                existing["parent"] = existing["parent"] or parent

    pinned = {_string(v.get("rpid_str") or v.get("rpid"))
              for v in _list(bundle.get("pinned")) if isinstance(v, dict)}
    involved = set()
    for group, items in groups:
        for root in items:
            if not isinstance(root, dict):
                continue
            rid = _string(root.get("rpid_str") or root.get("rpid"))
            parent = _string(root.get("root_str") or root.get("root") or root.get("root_rpid"))
            if group == "up_replied" or (parent in ("", "0", rid) and up_uid and any(
                author_id(v) == up_uid
                for v in [root, *_list(root.get("replies"))] if isinstance(v, dict)
            )):
                involved.add(rid)
    inserted = 0
    for rpid, enough in combined.items():
        item = enough["item"]
        member = _dict(item.get("member"))
        author_mid = author_id(item)
        content = item.get("content")
        message = _string(_dict(content).get("message", item.get("message", item.get("body"))))
        if not message and isinstance(content, str):
            message = content
        payload = dict(item)
        payload.setdefault("_archive_v2", {})
        if isinstance(payload["_archive_v2"], dict):
            payload["_archive_v2"].update(
                {
                    "carrier_kind": carrier_kind,
                    "carrier_title": carrier_title,
                    "source_url": source_url,
                    "up_uid": up_uid,
                    "labels": sorted(enough["labels"]),
                    "inferred": inferred,
                }
            )
        if store.add_comment(
            connection,
            row=row,
            carrier_kind=carrier_kind,
            rtype=rtype,
            oid=oid,
            rpid=rpid,
            root_rpid=enough["root"],
            parent_rpid=enough["parent"],
            author_mid=author_mid,
            author_name=_string(member.get("uname", item.get("author_name"))),
            is_up=bool(up_uid and author_mid == up_uid),
            labels=enough["labels"],
            body=message,
            like_count=_integer(item.get("like")),
            ctime=_integer(item.get("ctime")),
            payload=payload,
            inferred=inferred,
            is_pinned=rpid in pinned or bool(item.get("is_pinned")),
            has_up_reply=(rpid in involved or bool(item.get("has_up_reply"))
                          or bool(_dict(item.get("up_action")).get("reply"))),
        ):
            inserted += 1
    return inserted


def _extract_text_document(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row
) -> None:
    relpath = row["relpath"]
    name = PurePosixPath(relpath).name.lower()
    if name.endswith(".comments.md"):
        return
    if row["role"] == "markdown":
        # Structured companions already index the same upstream content.
        parent = PurePosixPath(relpath).parent
        stem = PurePosixPath(name).stem
        if name in {"profile.md", "dynamic.md", "article.md"}:
            return
        if any(part in {"profile", "dynamics", "articles"} for part in parent.parts):
            return
        title = stem
        body = _text(store, row)
        for line in body.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        store.add_record(
            connection,
            row=row,
            kind="document",
            item_key=relpath,
            title=title,
            body=body,
            payload={"path": relpath},
            method="archive-v2/markdown",
        )


def extract_version(
    connection: sqlite3.Connection,
    *,
    store: ArchiveStore,
    row: sqlite3.Row,
    source_root: Path,
    platform: str,
    target_id: str,
    target_uid: str | None,
    strict: bool = False,
) -> None:
    """Extract from one immutable version.

    INSERT OR IGNORE makes a repeat extraction inert. The raw file remains the
    authority for every upstream field that this queryable projection omits.
    """

    from .attachments import extract_attachment
    from .content import extract_article, extract_dynamic
    from .details import extract_collections, extract_comment_bundle, extract_favorites, extract_profile

    role = row["role"]
    try:
        if role == "video_metadata":
            value = _load_json(store, row)
            if value is not None:
                key = extract_video(store, connection, row, value)
                if key and key != row["item_key"]:
                    connection.execute(
                        "UPDATE file_versions SET item_key=? WHERE id=?",
                        (key, row["id"]),
                    )
        elif role in {"json", "comments"}:
            value = _load_json(store, row)
            if value is None:
                return
            if role == "comments":
                extract_comments(
                    store,
                    connection,
                    row,
                    value,
                    target_uid=target_uid,
                )
                extract_comment_bundle(store, connection, row, value, target_uid=target_uid)
            else:
                json_role = _json_role(row)
                if row["relpath"].startswith("profile/snapshots/") or row["relpath"] == "profile/profile.json":
                    from .profile_history import sample
                    sample(connection, row, value)
                    if row["relpath"].startswith("profile/snapshots/"):
                        return
                if row["relpath"] == "profile/history/observations.json":
                    from .profile_history import extract_history

                    extract_history(store, connection, row, value)
                elif json_role == "profile":
                    extract_profile(store, connection, row, value)
                elif json_role == "dynamic":
                    extract_dynamic(store, connection, row, value)
                elif json_role == "article":
                    extract_article(store, connection, row, value)
                elif json_role == "favorite":
                    extract_favorites(store, connection, row, value)
                elif json_role == "collections":
                    extract_collections(store, connection, row, value)
        elif role in {"subtitle", "danmaku", "image", "profile_image", "inline_image"}:
            extract_attachment(store, connection, row)
        elif role in {"markdown", "text"}:
            _extract_text_document(store, connection, row)
    except (ArchiveV2Error, OSError, UnicodeError, ValueError, TypeError) as exc:
        if strict:
            raise
        # A malformed optional projection must not prevent the original file
        # from being retained. Store the extraction failure on the file.
        try:
            metadata = {
                "extract_error": f"{type(exc).__name__}: {exc}",
                "method": "archive-v2/extract",
            }
            connection.execute(
                "UPDATE file_versions SET metadata_json=? WHERE id=?",
                (canonical_json(metadata), row["id"]),
            )
        except sqlite3.Error:
            pass
