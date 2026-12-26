"""Queryable projections of Bilibili snapshots and comment packages."""

from __future__ import annotations

import json
from pathlib import PurePosixPath
import re
import sqlite3
from typing import Any

from .extract import (
    _adjacent_carrier,
    _dict,
    _integer,
    _list,
    _load_json,
    _normal_carrier,
    _platform_time,
    _string,
)
from .store import ArchiveStore


def extract_profile(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any, *, fallback=False
) -> str:
    if not isinstance(value, dict):
        return ""
    user = _dict(value.get("user_info"))
    key = _string(value.get("uid") or user.get("mid"))
    if not key:
        return ""
    relation = _dict(value.get("relation_stat"))
    upstat = _dict(value.get("upstat"))
    sidecar = _collection_sidecar(store, connection, row)
    collections = _list(sidecar if value.get("collections") is None else value["collections"])
    payload = {
        "uid": key,
        "mid": _string(user.get("mid")),
        "face": _string(user.get("face")),
        "top_photo": _string(user.get("top_photo")),
        "top_photo_v2": {
            "l_img": _string(_dict(user.get("top_photo_v2")).get("l_img"))
        },
        "avatar_relpath": value.get("avatar_relpath"),
        "banner_relpath": value.get("banner_relpath"),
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
        method="archive-v2/profile-fallback" if fallback else "archive-v2/profile-json",
    )
    if not fallback and collections and collections != sidecar:
        _collection_items(store, connection, row, collections)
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
        "mtime": _integer(folder.get("mtime")),
        "ctime": _integer(folder.get("ctime")),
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
        published_at=payload["fetched_at"],
        payload=payload,
        method="archive-v2/favorite-json",
    )
    seen = set()
    for index, media in enumerate(medias):
        item = _dict(media)
        media_key = _string(item.get("bvid") or item.get("id")) or f"position:{index}"
        if media_key in seen:
            media_key = f"{media_key}:position:{index}"
        seen.add(media_key)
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
                "position": index,
                "type": _integer(item.get("type")),
                "upper_mid": _string(_dict(item.get("upper")).get("mid")),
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


def _collection_sidecar(store, connection, row):
    path = PurePosixPath(row["relpath"]).with_name("collections.json")
    sibling = connection.execute(
        """
        SELECT fv.sha256, fv.size FROM file_seen profile
        JOIN deliveries d ON d.id=profile.delivery_id
        JOIN file_seen other ON other.delivery_id=d.id
        JOIN file_versions fv ON fv.id=other.file_version_id
        WHERE profile.file_version_id=? AND fv.platform=? AND fv.target_id=?
          AND fv.relpath=?
        ORDER BY d.sequence LIMIT 1
        """,
        (row["id"], row["platform"], row["target_id"], path.as_posix()),
    ).fetchone()
    return _load_json(store, sibling) if sibling is not None else None


def _collection_items(store, connection, row, collections):
    for position, raw in enumerate(collections):
        if not isinstance(raw, dict):
            continue
        meta = raw["meta"] if isinstance(raw.get("meta"), dict) else raw
        season = _string(meta.get("season_id"))
        series = _string(meta.get("series_id"))
        valid_season = season.isascii() and season.isdigit() and bool(season.strip("0"))
        valid_series = series.isascii() and series.isdigit() and bool(series.strip("0"))
        known = valid_season != valid_series
        key = (
            f"season:{season}"
            if known and valid_season
            else f"series:{series}"
            if known and valid_series
            else f"unknown:{row['relpath']}:{row['sha256']}:{position}"
        )
        name = _string(meta.get("name"))
        title = _string(meta.get("title"))
        description = _string(meta.get("description"))
        store.add_record(
            connection,
            row=row,
            kind="collection",
            item_key=key,
            title=name or title,
            body=description,
            payload={
                "kind": key.split(":")[0],
                **({} if known else {"raw": raw}),
                "season_id": season,
                "series_id": series,
                "position": position,
                "name": name,
                "title": title,
                "description": description,
                "total": _integer(meta.get("total")),
            },
            method="archive-v2/collections-json",
        )


def extract_collections(store, connection, row, value):
    if isinstance(value, list):
        store.add_record(
            connection,
            row=row,
            kind="collections",
            item_key=row["relpath"],
            payload={"collections": value, "collection_count": len(value)},
            method="archive-v2/collections-json",
        )
        _collection_items(store, connection, row, value)


def extract_comment_bundle(store, connection, row, value, *, target_uid):
    """Keep package-level metadata even when no comments were selected."""
    if not isinstance(value, (dict, list)):
        return
    bundle = _dict(value)
    first = connection.execute(
        "SELECT carrier_kind, rtype, oid, payload_json, inferred_json "
        "FROM comments WHERE file_version_id=? LIMIT 1",
        (row["id"],),
    ).fetchone()
    if first:
        kind, rtype, oid = first["carrier_kind"], first["rtype"], first["oid"]
        context = _dict(json.loads(first["payload_json"]).get("_archive_v2"))
        title = _string(context.get("carrier_title"))
        url = _string(context.get("source_url"))
        inferred = json.loads(first["inferred_json"])
    else:
        kind = _normal_carrier(bundle.get("carrier_kind"))
        title = _string(bundle.get("carrier_title"))
        url = _string(bundle.get("source_url"))
        oid = _string(bundle.get("oid_str") or bundle.get("oid"))
        rtype = _integer(bundle.get("type", bundle.get("rtype")))
        inferred = {}
        path = PurePosixPath(row["relpath"])
        match = re.fullmatch(r"(\d+)-(.+)\.json", path.name, re.I)
        if path.parent.name == "comments" and match:
            if rtype is None:
                rtype = int(match[1])
                inferred["type"] = "filename"
            if not oid:
                oid = match[2]
                inferred["oid"] = "filename"
        if not all((kind, title, url, oid)) or rtype is None:
            adjacent, heading, link, code, key = _adjacent_carrier(
                store, connection, row
            )
            for field, missing, fallback in (
                ("carrier_kind", not kind, adjacent),
                ("carrier_title", not title, heading),
                ("source_url", not url, link),
                ("type", rtype is None, code),
                ("oid", not oid, key),
            ):
                if missing and fallback:
                    inferred[field] = (
                        "adjacent-json"
                        if field != "carrier_kind" or (adjacent == "video" and (heading or link or key))
                        else "path"
                    )
            kind, title, url = kind or adjacent, title or heading, url or link
            oid = oid or key
            if rtype is None:
                rtype = code
        if not kind:
            kind = {1: "video", 12: "article", 11: "dynamic", 17: "dynamic"}.get(
                rtype, ""
            )
            if kind:
                inferred["carrier_kind"] = "comment-type"
        if not _string(bundle.get("up_uid")) and target_uid:
            inferred["up_uid"] = "target"
    saved = connection.execute(
        "SELECT count(*) FROM comments WHERE file_version_id=?", (row["id"],)
    ).fetchone()[0]
    fetched = _string(bundle.get("fetched_at"))
    payload = {
        "carrier_kind": kind,
        "carrier_title": title,
        "source_url": url,
        "type": rtype,
        "oid": oid,
        "inferred": inferred,
        "up_uid": _string(bundle.get("up_uid")) or target_uid or "",
        "strategy": _dict(bundle.get("strategy")),
        "fetched_at": fetched,
        "total_count": _integer(bundle.get("total_count")),
        "saved_count": saved,
        "pinned_count": len(_list(bundle.get("pinned"))),
        "top_count": len(_list(bundle.get("top"))),
        "up_replied_count": len(_list(bundle.get("up_replied"))),
    }
    store.add_record(
        connection,
        row=row,
        kind="comment_bundle",
        item_key=f"{kind}:{rtype}:{oid}"
        if oid and rtype is not None
        else row["relpath"],
        source_url=url,
        published_at=fetched,
        payload=payload,
        method="archive-v2/comment-bundle-json",
    )
