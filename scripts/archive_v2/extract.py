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


def _html_text(value: Any) -> str:
    text = _string(value)
    if not text:
        return ""
    return HTML_TAG.sub(" ", unescape(text)).replace("\xa0", " ").strip()


def _compact_lines(values: Iterable[str]) -> str:
    result: list[str] = []
    for value in values:
        line = value.strip()
        if line and (not result or result[-1] != line):
            result.append(line)
    return "\n".join(result)


def extract_video(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> str:
    if not isinstance(value, dict):
        return ""
    object_type = _string(value.get("_type"))
    key = (
        _string(value.get("id"))
        or _string(value.get("display_id"))
        or row["item_key"]
    )
    if object_type == "playlist":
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
                "entry_count": _integer(value.get("playlist_count"))
                or _integer(value.get("n_entries")),
            },
            method="archive-v2/video-json",
        )
        return key
    if not key:
        return ""
    payload = {
        "id": key,
        "display_id": _string(value.get("display_id")),
        "bvid": _string(value.get("bvid")),
        "aid": _string(value.get("aid")),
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


def _dynamic_text(dynamic: dict[str, Any]) -> str:
    modules = _dict(dynamic.get("modules"))
    module_dynamic = _dict(modules.get("module_dynamic"))
    chunks: list[str] = []
    for path in (
        ("desc", "text"),
        ("major", "opus", "title"),
        ("major", "opus", "summary", "text"),
        ("major", "archive", "title"),
        ("major", "article", "title"),
        ("major", "common", "title"),
    ):
        value: Any = module_dynamic
        for part in path:
            value = _dict(value).get(part)
        if text := _string(value).strip():
            chunks.append(text)
    return "\n".join(dict.fromkeys(chunks))


def extract_dynamic(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> str:
    if not isinstance(value, dict):
        return ""
    key = _string(value.get("id_str"))
    if not key:
        return ""
    modules = _dict(value.get("modules"))
    author = _dict(modules.get("module_author"))
    stats = _dict(modules.get("module_stat"))
    basic = _dict(value.get("basic"))
    body = _dynamic_text(value)
    payload = {
        "id_str": key,
        "type": _string(value.get("type")),
        "author": _string(author.get("name")),
        "author_mid": _string(author.get("mid")),
        "pub_ts": author.get("pub_ts"),
        "pub_time": _string(author.get("pub_time")),
        "text": body,
        "like_count": _integer(_dict(stats.get("like")).get("count")),
        "comment_count": _integer(_dict(stats.get("comment")).get("count")),
        "forward_count": _integer(_dict(stats.get("forward")).get("count")),
        "comment_oid": _string(basic.get("comment_id_str")) or key,
        "comment_type": _integer(basic.get("comment_type")) or 17,
        "has_original": isinstance(value.get("orig"), dict),
    }
    store.add_record(
        connection,
        row=row,
        kind="dynamic",
        item_key=key,
        title=body.splitlines()[0][:120] if body else f"动态 {key}",
        body=body,
        source_url=f"https://t.bilibili.com/{key}",
        published_at=_platform_time(author.get("pub_ts")),
        payload=payload,
        method="archive-v2/dynamic-json",
    )
    return key


def _article_body(detail: Any, html_text: str) -> str:
    if not isinstance(detail, dict):
        return _html_text(html_text)
    chunks: list[str] = []

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("words", "text", "content", "latex_content"):
                value = node.get(key)
                if isinstance(value, str) and key != "content":
                    chunks.append(value)
            if isinstance(node.get("content"), str):
                chunks.append(node["content"])
            for key, child in node.items():
                if key in {"words", "text", "latex_content"}:
                    continue
                if key == "content" and isinstance(child, str):
                    continue
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    paragraphs = _dict(detail.get("content")).get("paragraphs")
    if isinstance(paragraphs, list):
        visit(paragraphs)
    else:
        modules = detail.get("modules")
        if not isinstance(modules, list):
            modules = _dict(detail.get("item")).get("modules")
        visit(modules)
    return _compact_lines(chunks) or _html_text(html_text)


def extract_article(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> str:
    if not isinstance(value, dict) or not _string(value.get("cv_id")):
        return ""
    key = _string(value.get("cv_id"))
    meta = _dict(value.get("meta"))
    author = _dict(meta.get("author"))
    stats = _dict(meta.get("stats"))
    body = _article_body(value.get("opus_detail"), _string(value.get("html_text")))
    payload = {
        "cv_id": key,
        "opus_id": _string(value.get("opus_id")),
        "title": _string(meta.get("title")),
        "author": _string(author.get("name")),
        "author_mid": _string(author.get("mid")),
        "category": _string(_dict(meta.get("category")).get("name")),
        "publish_time": meta.get("publish_time"),
        "summary": _string(meta.get("summary")),
        "body": body,
        "view_count": _integer(stats.get("view")),
        "like_count": _integer(stats.get("like")),
        "reply_count": _integer(stats.get("reply")),
    }
    store.add_record(
        connection,
        row=row,
        kind="article",
        item_key=key,
        title=payload["title"],
        body=body or payload["summary"],
        source_url=f"https://www.bilibili.com/read/cv{key}",
        published_at=_platform_time(meta.get("publish_time")),
        payload=payload,
        method="archive-v2/article-json",
    )
    return key


def extract_profile(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> str:
    if not isinstance(value, dict):
        return ""
    user = _dict(value.get("user_info"))
    key = _string(value.get("uid") or user.get("mid"))
    if not key:
        return ""
    relation = _dict(value.get("relation_stat"))
    upstat = _dict(value.get("upstat"))
    collections = _list(value.get("collections"))
    payload = {
        "uid": key,
        "fetched_at": _string(value.get("fetched_at")),
        "name": _string(user.get("name")),
        "sign": _string(user.get("sign")),
        "level": _integer(user.get("level")),
        "official_title": _string(_dict(user.get("official")).get("title")),
        "follower": _integer(relation.get("follower")),
        "following": _integer(relation.get("following")),
        "archive_views": _integer(_dict(upstat.get("archive")).get("view")),
        "likes": _integer(upstat.get("likes")),
        "collection_count": len(collections),
        "collections": collections,
    }
    store.add_record(
        connection,
        row=row,
        kind="profile",
        item_key=key,
        title=payload["name"],
        body=payload["sign"],
        source_url=f"https://space.bilibili.com/{key}",
        published_at=payload["fetched_at"],
        payload=payload,
        method="archive-v2/profile-json",
    )
    return key


def extract_favorites(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> str:
    if not isinstance(value, dict):
        return ""
    folder = _dict(value.get("folder"))
    key = _string(folder.get("id"))
    if not key:
        return ""
    medias = _list(value.get("medias"))
    payload = {
        "folder_id": key,
        "title": _string(folder.get("title")),
        "media_count": _integer(folder.get("media_count")),
        "saved_count": len(medias),
        "fetched_at": _string(value.get("fetched_at")),
    }
    store.add_record(
        connection,
        row=row,
        kind="favorite",
        item_key=key,
        title=payload["title"],
        body="\n".join(
            _string(_dict(item).get("title"))
            for item in medias
            if _string(_dict(item).get("title"))
        ),
        published_at=payload["fetched_at"],
        payload=payload,
        method="archive-v2/favorite-json",
    )
    for index, media in enumerate(medias):
        item = _dict(media)
        media_key = _string(item.get("bvid") or item.get("id")) or str(index)
        store.add_record(
            connection,
            row=row,
            kind="favorite_item",
            item_key=f"{key}:{media_key}",
            title=_string(item.get("title")),
            body=_string(_dict(item.get("upper")).get("name")),
            source_url=(
                f"https://www.bilibili.com/video/{_string(item.get('bvid'))}"
                if _string(item.get("bvid"))
                else ""
            ),
            published_at=_platform_time(item.get("fav_time")),
            payload={
                "folder_id": key,
                "bvid": _string(item.get("bvid")),
                "id": _string(item.get("id")),
                "title": _string(item.get("title")),
                "upper": _string(_dict(item.get("upper")).get("name")),
                "duration": item.get("duration"),
                "fav_time": item.get("fav_time"),
            },
            method="archive-v2/favorite-json",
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


def _extract_subtitle(
    store: ArchiveStore,
    connection: sqlite3.Connection,
    row: sqlite3.Row,
) -> bool:
    text = _text(store, row).replace("\r\n", "\n").replace("\r", "\n")
    file_format = row["format"]
    lines: list[str] = []
    if file_format == "srt":
        for block in re.split(r"\n\s*\n", text):
            block_lines = block.splitlines()
            content = [
                line
                for line in block_lines
                if line.strip()
                and not line.strip().isdigit()
                and "-->" not in line
            ]
            lines.extend(content)
    elif file_format == "vtt":
        for line in text.splitlines():
            stripped = line.strip()
            if (
                not stripped
                or stripped == "WEBVTT"
                or stripped.startswith(("NOTE", "STYLE", "REGION"))
                or "-->" in stripped
                or stripped.isdigit()
            ):
                continue
            lines.append(HTML_TAG.sub("", stripped))
    elif file_format in {"ass", "ssa"}:
        in_events = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("["):
                in_events = stripped.lower() == "[events]"
                continue
            if in_events and stripped.lower().startswith("dialogue:"):
                _, _, body = stripped.partition(":")
                fields = body.split(",", 9)
                if len(fields) == 10:
                    lines.append(ASS_OVERRIDE.sub("", fields[-1]).replace(r"\N", "\n"))
    elif file_format == "lrc":
        lines = [
            re.sub(r"\[[^\]]+\]", "", line)
            for line in text.splitlines()
            if not re.match(r"^\[(?:ar|al|ti|by|offset|re|ve):", line, re.I)
        ]
    body = _compact_lines(lines)
    if not body:
        return False
    key = (
        f"{row['item_key'] or row['relpath']}:{row['language'] or 'unknown'}"
    )
    store.add_record(
        connection,
        row=row,
        kind="subtitle",
        item_key=key,
        title=PurePosixPath(row["relpath"]).name,
        body=body,
        payload={
            "video_id": row["item_key"],
            "language": row["language"],
            "format": file_format,
            "text": body,
        },
        method=f"archive-v2/subtitle-{file_format}",
    )
    return True


def _dict_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_dict_text(item) for item in value)
    if isinstance(value, dict):
        return "".join(_dict_text(child) for child in value.values())
    return ""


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
          AND (? != 'video' OR EXISTS (
            SELECT 1 FROM file_seen same_batch
            WHERE same_batch.file_version_id=? AND same_batch.delivery_id=d.id
          ))
          AND d.sequence <= (
            SELECT min(first.sequence) FROM file_seen seen
            JOIN deliveries first ON first.id=seen.delivery_id
            WHERE seen.file_version_id=?
          )
        ORDER BY d.sequence DESC, fv.id DESC LIMIT 1
        """,
        (row["platform"], row["target_id"], companion.as_posix(), kind, row["id"], row["id"]),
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
        key = _string(data.get("cv_id"))
        return (
            kind, _string(_dict(data.get("meta")).get("title")),
            f"https://www.bilibili.com/read/cv{key}" if key else "", 12, key,
        )
    # A video-style suffix alone is not enough to override another stated type.
    if not data:
        return "", "", "", None, ""
    return kind, _string(data.get("title")), _string(data.get("webpage_url")), 1, _string(data.get("aid"))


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
        root = _string(value.get("root") or value.get("root_rpid"))
        parent = _string(value.get("parent") or value.get("parent_rpid"))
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
    oid = _string(bundle.get("oid"))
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
                if not oid and _string(item.get("oid")):
                    oid = _string(item["oid"])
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
            inferred["carrier_kind"] = "adjacent-json" if kind == "video" else "path"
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

    inserted = 0
    for rpid, enough in combined.items():
        item = enough["item"]
        member = _dict(item.get("member"))
        author_mid = _string(member.get("mid", item.get("author_mid")))
        content = item.get("content")
        message = _string(_dict(content).get("message", item.get("message", item.get("body"))))
        if not message and isinstance(content, str):
            message = content
        payload = dict(item)
        payload.setdefault("_archive_v2", {})
        if isinstance(payload["_archive_v2"], dict):
            payload["_archive_v2"].update(
                {
                    "carrier_kind": carrier_kind or "unknown",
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
            carrier_kind=carrier_kind or "unknown",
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
) -> None:
    """Extract from one immutable version.

    INSERT OR IGNORE makes a repeat extraction inert. The raw file remains the
    authority for every upstream field that this queryable projection omits.
    """

    role = row["role"]
    try:
        if role == "video_metadata":
            value = _load_json(store, row)
            if value is not None:
                key = extract_video(store, connection, row, value)
                if key and not row["item_key"]:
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
            else:
                json_role = _json_role(row)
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
                elif json_role == "collections" and isinstance(value, list):
                    store.add_record(
                        connection,
                        row=row,
                        kind="collections",
                        item_key=row["relpath"],
                        body="\n".join(
                            _string(_dict(item).get("name"))
                            for item in value
                            if _string(_dict(item).get("name"))
                        ),
                        payload={"collections": value},
                        method="archive-v2/collections-json",
                    )
                elif (
                    isinstance(value, dict)
                    and "company_count" in value
                    and "videos" in value
                ):
                    store.add_record(
                        connection,
                        row=row,
                        kind="collection",
                        item_key=row["relpath"],
                        title=_string(value.get("title")),
                        body=_string(value.get("description")),
                        payload={
                            "id": _string(
                                value.get("season_id")
                                or value.get("series_id")
                                or value.get("id")
                            ),
                            "title": _string(value.get("title")),
                            "description": _string(value.get("description")),
                        },
                        method="archive-v2/collection-json",
                    )
        elif role == "subtitle":
            _extract_subtitle(store, connection, row)
        elif role in {"markdown", "text"}:
            _extract_text_document(store, connection, row)
    except (ArchiveV2Error, OSError, UnicodeError, ValueError, TypeError) as exc:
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
