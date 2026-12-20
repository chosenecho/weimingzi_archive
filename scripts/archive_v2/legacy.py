"""Import facts that exist only in an old downstream SQLite snapshot.

This is a one-time migration reader. Normal format 2 ingestion never opens a
legacy database.
"""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
from typing import Any

from .store import ArchiveStore, ArchiveV2Error, canonical_json, validate_time


def _digest(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _rows(
    connection: sqlite3.Connection, table: str
) -> list[dict[str, Any]]:
    cursor = connection.execute(f'SELECT * FROM "{table}"')
    return [dict(row) for row in cursor.fetchall()]


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    return canonical_json(value)


def _first_line(value: Any, limit: int = 120) -> str:
    return _text(value).strip().splitlines()[0][:limit] if _text(value).strip() else ""


def _legacy_items(
    connection: sqlite3.Connection,
    *,
    platform: str,
    target_id: str,
) -> list[dict[str, str]]:
    tables = _tables(connection)
    result: list[dict[str, str]] = []

    def add(
        kind: str,
        item_key: str,
        *,
        title: Any = "",
        body: Any = "",
        source_url: Any = "",
        published_at: Any = "",
        row: dict[str, Any] | None = None,
    ) -> None:
        result.append(
            {
                "platform": platform,
                "target_id": target_id,
                "kind": kind,
                "item_key": _text(item_key),
                "title": _first_line(title),
                "body": _text(body),
                "source_url": _text(source_url),
                "published_at": _text(published_at),
                "payload_json": canonical_json(row or {}),
            }
        )

    if "comments" in tables:
        for row in _rows(connection, "comments"):
            carrier = _text(row.get("carrier_kind"))
            oid = _text(row.get("oid"))
            rtype = _text(row.get("rtype") or -1)
            rpid = _text(row.get("rpid"))
            add(
                "comment",
                f"{carrier}:{rtype}:{oid}:{rpid}",
                body=row.get("content"),
                published_at=row.get("published_at") or row.get("fetched_at"),
                row=row,
            )
    if "videos" in tables:
        for row in _rows(connection, "videos"):
            add(
                "video",
                row.get("video_id"),
                title=row.get("title"),
                body=row.get("description") or row.get("subtitle_text"),
                source_url=row.get("webpage_url"),
                published_at=row.get("upload_date") or row.get("updated_at"),
                row=row,
            )
    if "dynamics" in tables:
        for row in _rows(connection, "dynamics"):
            add(
                "dynamic",
                row.get("dynamic_id"),
                title=_first_line(row.get("text_content"))
                or f"动态 {_text(row.get('dynamic_id'))}",
                body=row.get("text_content") or row.get("markdown_content"),
                published_at=row.get("published_at") or row.get("pub_ts"),
                row=row,
            )
    if "articles" in tables:
        for row in _rows(connection, "articles"):
            cv_id = _text(row.get("cv_id"))
            add(
                "article",
                cv_id,
                title=row.get("title"),
                body=row.get("text_content") or row.get("summary"),
                source_url=f"https://www.bilibili.com/read/cv{cv_id}" if cv_id else "",
                published_at=row.get("published_at") or row.get("pub_ts"),
                row=row,
            )
    if "profiles" in tables:
        for row in _rows(connection, "profiles"):
            uid = _text(row.get("uid"))
            add(
                "profile",
                uid or target_id,
                title=row.get("name"),
                body=row.get("sign"),
                source_url=f"https://space.bilibili.com/{uid}" if uid else "",
                published_at=row.get("updated_at"),
                row=row,
            )
    if "profile_snapshots" in tables:
        for row in _rows(connection, "profile_snapshots"):
            add(
                "profile_snapshot",
                f"{_text(row.get('target_id'))}:{_text(row.get('fetched_at'))}:"
                f"{_text(row.get('id'))}",
                title="主页历史统计",
                body=canonical_json(row),
                published_at=row.get("fetched_at"),
                row=row,
            )
    if "favorites" in tables:
        for row in _rows(connection, "favorites"):
            add(
                "favorite",
                row.get("media_id"),
                title=row.get("title"),
                published_at=row.get("updated_at"),
                row=row,
            )
    if "favorite_items" in tables:
        for row in _rows(connection, "favorite_items"):
            media_id = _text(row.get("media_id"))
            item_id = _text(row.get("bvid"))
            add(
                "favorite_item",
                f"{media_id}:{item_id}",
                title=row.get("title"),
                body=row.get("upper_name"),
                source_url=row.get("url"),
                published_at=row.get("fav_time"),
                row=row,
            )
    return result


def import_legacy_database(
    store: ArchiveStore,
    database: str | Path,
    *,
    source_key: str,
    label: str,
    observed_at: str,
    platform: str,
    target_id: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Import supported business rows without pretending they are raw files."""

    path = Path(database).resolve()
    if not path.is_file():
        raise ArchiveV2Error(f"Legacy database is missing: {path}")
    stamp = validate_time(observed_at)
    digest = _digest(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
        source.row_factory = sqlite3.Row
        schema_version = None
        if "schema_migrations" in _tables(source):
            row = source.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()
            if row:
                schema_version = row[0]
        items = _legacy_items(source, platform=platform, target_id=target_id)
    with store.connection() as target:
        existing = target.execute(
            "SELECT id,source_sha256 FROM legacy_sources WHERE source_key=?",
            (source_key,),
        ).fetchone()
        if existing:
            if existing["source_sha256"] != digest:
                raise ArchiveV2Error(
                    f"Legacy source key was reused with a different database: {source_key}"
                )
            inserted = 0
        else:
            existing_id = target.execute(
                """
                INSERT INTO legacy_sources(
                    source_key,label,source_sha256,observed_at,schema_version,
                    metadata_json
                ) VALUES(?,?,?,?,?,?)
                """,
                (
                    source_key,
                    label,
                    digest,
                    stamp,
                    schema_version,
                    canonical_json(metadata or {}),
                ),
            ).lastrowid
            before = target.execute(
                "SELECT count(*) FROM legacy_observations"
            ).fetchone()[0]
            target.executemany(
                """
                INSERT OR IGNORE INTO legacy_observations(
                    source_id,platform,target_id,kind,item_key,title,body,
                    source_url,published_at,payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    (
                        existing_id,
                        item["platform"],
                        item["target_id"],
                        item["kind"],
                        item["item_key"],
                        item["title"],
                        item["body"],
                        item["source_url"],
                        item["published_at"],
                        item["payload_json"],
                    )
                    for item in items
                ),
            )
            inserted = (
                target.execute("SELECT count(*) FROM legacy_observations").fetchone()[0]
                - before
            )
            normal_records = {
                (row[0], row[1], row[2], row[3])
                for row in target.execute(
                    "SELECT DISTINCT platform,target_id,kind,item_key FROM records"
                )
            }
            normal_comments = {
                (row[0], row[1], row[2])
                for row in target.execute(
                    """
                    SELECT DISTINCT platform,target_id,
                      carrier_kind||':'||rtype||':'||oid||':'||rpid
                    FROM comments
                    """
                )
            }
            search_rows: list[tuple[Any, ...]] = []
            seen: set[tuple[str, str, str]] = set()
            for item in items:
                if item["kind"] == "profile_snapshot":
                    continue
                identity = (
                    item["target_id"],
                    "comment" if item["kind"] == "comment" else item["kind"],
                    item["item_key"],
                )
                if identity in seen:
                    continue
                if item["kind"] == "comment":
                    if (item["platform"], item["target_id"], item["item_key"]) in normal_comments:
                        continue
                    value = ("", item["body"], "", "")
                else:
                    key = (
                        item["platform"],
                        item["target_id"],
                        item["kind"],
                        item["item_key"],
                    )
                    if key in normal_records:
                        continue
                    value = (
                        item["title"],
                        item["body"],
                        item["source_url"],
                        item["published_at"],
                    )
                seen.add(identity)
                search_rows.append(
                    (
                        item["target_id"],
                        identity[1],
                        item["item_key"],
                        value[0],
                        value[1],
                        value[2],
                        value[3],
                        f"legacy-db:{existing_id}",
                    )
                )
            target.executemany(
                "INSERT INTO search_fts VALUES(?,?,?,?,?,?,?,?)", search_rows
            )
            store.register_search_rows(target)
            target.commit()
    counts: dict[str, int] = {}
    for item in items:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    return {"inserted": inserted, "rows": len(items), **counts}
