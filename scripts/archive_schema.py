"""Public Archive schema. Delta databases omit secondary indexes."""

import json

from archive_common import make_source_url


PARENTS = {"videos": ("video", "video_id", "aid"),
           "dynamics": ("dynamic", "dynamic_id", "comment_oid"),
           "articles": ("article", "cv_id", None)}


CATALOG_FIELDS = {"videos": "video_csv_by_group", "dynamics": "dyn_csv_by_group", "articles": "art_csv_by_group"}


def parent_oid(table, row):
    _, key, alt = PARENTS[table]
    return str(row.get(alt) or row[key])


def video_fields(group):
    fields = ["video_id", "upload_date", "title", "duration_sec", "view_count", "like_count",
              "comment_count", "has_platform_srt", "source_url"]
    if group == "bili_23191782":
        fields.insert(1, "aid")
        fields.insert(-2, "archived_comments")
    return fields


def video_row(group, row, counts, has_srt, *, baseline=False):
    vid = str(row["video_id"])
    url = row.get("webpage_url")
    if not url:
        # Historic full catalogs use the video ID verbatim, even for multi-part IDs.
        url = (f"https://www.bilibili.com/video/{vid}" if baseline and group == "bili_23191782"
               else make_source_url(group, vid))
    duration = row.get("duration")
    result = dict(video_id=vid, upload_date=row.get("upload_date") or "", title=row.get("title") or "",
                  duration_sec=round(float(duration), 1) if duration is not None else "",
                  has_platform_srt=int(bool(row.get("subtitle_relpath") or has_srt)), source_url=url)
    for key in ("view_count", "like_count", "comment_count"):
        result[key] = row[key] if row.get(key) is not None else ""
    if group == "bili_23191782":
        aid = str(row.get("aid") or "")
        result.update(aid=aid, archived_comments=counts.get((group, "video", aid), 0))
    return result


def post_row(group, kind, row, counts, *, baseline=False):
    """Preserve dictionary order for the baseline CSV header."""
    published = row.get("published_at") or ""
    if kind == "dynamic":
        key = str(row["dynamic_id"])
        oid = str(row.get("comment_oid") or key)
        forward = row.get("is_forward") or 0
        result = dict(dynamic_id=key, published_at=published, dynamic_type=row.get("dynamic_type") or "",
                      is_forward=forward if baseline else int(forward))
        metrics = ("like_count", "comment_count", "forward_count")
    else:
        oid = str(row["cv_id"])
        result = dict(cv_id=oid, opus_id=row.get("opus_id") or "", published_at=published,
                      title=row.get("title") or "", category=row.get("category") or "")
        metrics = ("words", "view_count", "like_count", "reply_count")
    for field in metrics:
        result[field] = row[field] if row.get(field) is not None else ""
    result["archived_comments"] = counts.get((group, kind, oid), 0)
    try:
        images = json.loads(row.get("images_json") or "[]")
    except (ValueError, TypeError, RecursionError):
        images = []
    result["image_count"] = len(images)
    text = row.get("text_content" if kind == "dynamic" else "summary")
    preview = " ".join((text or "").split())
    if len(preview) > 120:
        preview = preview[:119] + "…" if baseline else preview[:120] + "..."
    if kind == "dynamic":
        result.update(text_preview=preview, source_url=f"https://t.bilibili.com/{key}")
    else:
        result.update(summary_preview=preview, source_url=f"https://www.bilibili.com/read/cv{oid}")
    return result


def _table(name, *fields):
    # Keep the original SQL text: the snapshot projection compares sqlite_master.sql.
    columns = ",\n        ".join(fields)
    return f"""
    CREATE TABLE IF NOT EXISTS {name} (
        {columns}
    )
    """


def _index(table, suffix, columns):
    return f"""
    CREATE INDEX IF NOT EXISTS idx_{table}_{suffix}
    ON {table}(target_id, {columns})
    """


def _text(*names):
    return (name + " TEXT" for name in names)


def _integers(*names):
    return (name + " INTEGER" for name in names)


def _required_text(*names):
    return (name + " TEXT NOT NULL" for name in names)


_TARGET = ("id INTEGER PRIMARY KEY AUTOINCREMENT", "target_id TEXT NOT NULL")
_PROFILE_COUNTS = tuple(_integers("follower", "following", "archive_views", "likes"))
_POST_FILES = (*_text("images_json", "folder_relpath", "raw_json"), "archived_at TEXT NOT NULL")


def _entity_table(table, key, *fields):
    return _table(table, *_TARGET, *fields, f"UNIQUE(target_id, {key})")


BILIYT_DDL: tuple[str, ...] = (
    _table("schema_migrations",
           "version INTEGER PRIMARY KEY",
           "applied_at TEXT NOT NULL",
           "description TEXT"),
    _table("profiles",
           "target_id TEXT PRIMARY KEY",
           "platform TEXT NOT NULL",
           *_text("uid", "name", "sign"),
           "level INTEGER",
           "official_title TEXT",
           *_PROFILE_COUNTS,
           *_text("avatar_relpath", "banner_relpath", "collections_json", "raw_json"),
           "updated_at TEXT NOT NULL"),
    _table("profile_snapshots",
           *_TARGET,
           "fetched_at TEXT NOT NULL",
           *_PROFILE_COUNTS),
    _index("profile_snapshots", "target", "fetched_at"),
    _entity_table("videos", "video_id",
                  *_required_text("platform", "video_id"),
                  *_text("aid", "title", "description", "uploader", "upload_date"),
                  "duration REAL",
                  *_integers("view_count", "like_count", "comment_count"),
                  *_text("webpage_url", "subtitle_text"),
                  *_text("video_relpath", "info_json_relpath", "subtitle_relpath", "thumbnail_relpath"),
                  "raw_json TEXT",
                  *_required_text("archived_at", "updated_at")),
    _index("videos", "target_date", "upload_date DESC"),
    _entity_table("dynamics", "dynamic_id",
                  "dynamic_id TEXT NOT NULL",
                  *_text("dynamic_type", "published_at"),
                  "pub_ts INTEGER",
                  *_text("author_name", "text_content", "markdown_content"),
                  "is_forward INTEGER NOT NULL DEFAULT 0",
                  *_text("orig_dynamic_id", "orig_text"),
                  *_integers("like_count", "comment_count", "forward_count"),
                  "comment_oid TEXT",
                  "comment_type INTEGER",
                  *_POST_FILES),
    _index("dynamics", "target_ts", "pub_ts DESC"),
    _entity_table("articles", "cv_id",
                  "cv_id TEXT NOT NULL",
                  *_text("opus_id", "title", "category", "published_at"),
                  "pub_ts INTEGER",
                  *_text("summary", "text_content", "markdown_content"),
                  *_integers("words", "view_count", "like_count", "reply_count"),
                  *_POST_FILES),
    _index("articles", "target_ts", "pub_ts DESC"),
    _entity_table("comments", "carrier_kind, oid, rpid",
                  *_required_text("carrier_kind", "oid"),
                  "rtype INTEGER NOT NULL",
                  "rpid TEXT NOT NULL",
                  *_text("root_rpid", "author_mid", "author_name"),
                  "is_up INTEGER NOT NULL DEFAULT 0",
                  "is_pinned INTEGER NOT NULL DEFAULT 0",
                  "has_up_reply INTEGER NOT NULL DEFAULT 0",
                  "content TEXT",
                  *_integers("like_count", "ctime"),
                  "published_at TEXT",
                  "fetched_at TEXT NOT NULL"),
    _index("comments", "carrier", "carrier_kind, oid"),
    _index("comments", "up", "is_up, is_pinned"),
    _entity_table("favorites", "media_id",
                  "media_id TEXT NOT NULL",
                  "title TEXT",
                  "media_count INTEGER",
                  "updated_at TEXT NOT NULL"),
    _entity_table("favorite_items", "media_id, bvid",
                  *_required_text("media_id", "bvid"),
                  *_text("title", "upper_name"),
                  "duration INTEGER",
                  *_text("fav_time", "url")),
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
        target_id UNINDEXED,
        kind UNINDEXED,
        item_id UNINDEXED,
        display_title UNINDEXED,
        title,
        body,
        published_at UNINDEXED,
        source_url UNINDEXED,
        tokenize = 'trigram'
    )
    """,
)

DELTA_DDL = tuple(sql for sql in BILIYT_DDL if not sql.lstrip().startswith("CREATE INDEX"))


def public_columns(connection, table):
    """Read the export whitelist from a freshly created destination table."""
    return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")') if row[1] != "id"]


def copy_archive_tables(db, source, groups, tables, *, schema="snapshot", replace=False, dates=None, carriers=None):
    """Copy only target columns from a frozen, read-only SQLite input."""
    db.execute(f"ATTACH DATABASE ? AS {schema}", (source.resolve().as_uri() + "?mode=ro",))
    placeholders = ",".join("?" for _ in groups)
    for table in tables:
        available = {r[1] for r in db.execute(f'PRAGMA {schema}.table_info("{table}")')}
        if "target_id" not in available:
            continue
        columns = [c for c in public_columns(db, table) if c in available]
        names = ",".join(f'"{c}"' for c in columns)
        query = f'FROM {schema}."{table}" WHERE target_id IN ({placeholders})'
        if table == "comments" and carriers is not None:
            db.execute("CREATE TEMP TABLE selected(g TEXT,k TEXT,oid TEXT,PRIMARY KEY(g,k,oid)) WITHOUT ROWID")
            db.executemany("INSERT INTO selected VALUES (?,?,?)", carriers)
            query += " AND (target_id,carrier_kind,oid) IN (SELECT * FROM temp.selected)"
        if schema == "archive" and (table in PARENTS or table == "comments"):
            # A present parent replaces the entire historical carrier, including an empty set.
            if table == "comments":
                keys = "target_id,carrier_kind,oid"
            else:
                kind, key, alt = PARENTS[table]
                oid = f"coalesce(nullif({alt},''),{key})" if alt in columns else key
                keys = f"target_id,'{kind}',{oid}"
            db.execute(f"DELETE FROM main.comments WHERE (target_id,carrier_kind,oid) IN "
                       f"(SELECT {keys} {query})", groups)
        conflict = "OR REPLACE" if replace else ""
        db.execute(f'INSERT {conflict} INTO main."{table}" ({names}) SELECT {names} {query}', groups)
        if table == "videos" and dates and "upload_date" in columns:
            db.executemany("UPDATE main.videos SET upload_date=? WHERE target_id='bili_23191782' "
                           "AND video_id=? AND coalesce(upload_date,'') IN ('','unknown')",
                           ((date, vid) for vid, date in dates.items()))
    # INSERT ... SELECT creates zero counters even for empty inputs, unlike row inserts.
    db.execute("DELETE FROM main.sqlite_sequence WHERE seq=0")


def comment_catalog(db, *, baseline=False):
    counts = {(group, kind, str(oid)): count for group, kind, oid, count in db.execute(
        "SELECT target_id,carrier_kind,oid,count(*) FROM comments GROUP BY target_id,carrier_kind,oid")}
    totals = {}
    for group, kind, count, carriers, pinned, up, first, last in db.execute("""
        SELECT target_id,carrier_kind,count(*),count(DISTINCT oid),sum(is_pinned),sum(is_up),
               min(substr(published_at,1,10)),max(substr(published_at,1,10))
        FROM comments GROUP BY target_id,carrier_kind
    """):
        item = dict(comments=count, carriers=carriers, pinned=pinned or 0, up_comments=up or 0)
        if baseline:
            item["date_min"] = first
        item["date_max"] = last if baseline else last or ""
        totals[group, kind] = item
    return counts, totals


COMMENT_FTS = {
    "target_id": "target_id", "kind": "'comment'", "item_id": "carrier_kind||':'||oid||':'||rpid",
    "display_title": "coalesce(author_name,'')", "title": "coalesce(author_name,'')",
    "body": "coalesce(content,'')", "published_at": "coalesce(published_at,'')", "source_url": "''",
}


def rebuild_archive_fts(db, *, baseline=False):
    """Index the public rows only. Preserve the different base and delta title/URL rules."""
    db.execute("DELETE FROM search_fts")

    def documents():
        for row in db.execute("SELECT * FROM videos"):
            group, vid, url = row["target_id"], row["video_id"], row["webpage_url"]
            if not baseline and not url:
                url = make_source_url(group, vid)
            yield group, "video", vid, row["title"], row["description"], row["upload_date"], url
            if row["subtitle_text"]:
                yield group, "subtitle", vid, row["title"], row["subtitle_text"], row["upload_date"], url
        for table, key, kind, prefix in (
            ("dynamics", "dynamic_id", "dynamic", "https://t.bilibili.com/"),
            ("articles", "cv_id", "article", "https://www.bilibili.com/read/cv"),
        ):
            for row in db.execute(f"SELECT * FROM {table}"):
                text = row["text_content"] or ""
                title = row["title"] if kind == "article" else (text[:120] if baseline else row["author_name"])
                body = text if baseline else text or row["markdown_content"]
                yield row["target_id"], kind, row[key], title, body, row["published_at"], prefix + str(row[key])

    insert = "INSERT INTO search_fts VALUES (?,?,?,?,?,?,?,?)"
    db.executemany(insert, ((group, kind, key, title or "", title or "", body or "", date or "", url or "")
                            for group, kind, key, title, body, date, url in documents()))
    comments = "SELECT " + ",".join(COMMENT_FTS.values()) + " FROM comments ORDER BY id"
    if baseline:
        db.execute("INSERT INTO search_fts " + comments)
    else:
        # Keep the original delta FTS segment boundaries when parents and comments coexist.
        db.executemany(insert, db.execute(comments))
