"""Pinned upstream contract and transactional refresh of derived catalogue rows."""

from pathlib import Path

from .contract_check import check_sources
from .store import ArchiveV2Error, _digest_file, classify_file

VERSION = "v0.2.2+ec8eb00"
COMMIT = "ec8eb0046f9ba138046d5ab3aa2aa03d276a3e8d"
DIGEST = "718095e672e0cdfefb4fc9f66b33a9525bf3337e81e1424c7e3cd5381e6a77bc"
PREVIOUS = "fbeb137d1435cb1ce7db23cf11fa41bfdf2ebad2e2df9ad0ced1818c7c821d41"


def check_contract(upstream: Path, *, online=False):
    return check_sources(upstream, online=online, expected=DIGEST, version=VERSION, commit=COMMIT)


def contract_current(db):
    return bool(db.execute(
        "SELECT 1 FROM meta WHERE key='contract_sha256' AND value=?", (DIGEST,)
    ).fetchone())


def mark_current(db):
    db.execute("INSERT OR REPLACE INTO meta VALUES ('contract_sha256',?)", (DIGEST,))


def prepare_flags(db):
    from .profile_history import prepare_samples
    prepare_samples(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS comment_flags (
            comment_id INTEGER PRIMARY KEY REFERENCES comments(id) ON DELETE CASCADE,
            is_pinned INTEGER NOT NULL, has_up_reply INTEGER NOT NULL
        )
    """)
    db.execute("DROP VIEW IF EXISTS current_comment_flags")
    db.execute("""
        CREATE VIEW current_comment_flags AS
        WITH facts AS (
            SELECT c.platform,c.target_id,c.carrier_kind AS carrier,
                   c.rtype||':'||c.oid||':'||c.rpid AS section_key,
                   f.is_pinned,f.has_up_reply,b.published_at AS fetched,
                   max(d.sequence) AS seq, c.id AS observation,0 AS legacy
            FROM comments c JOIN comment_flags f ON f.comment_id=c.id
            JOIN file_seen s ON s.file_version_id=c.file_version_id
            JOIN deliveries d ON d.id=s.delivery_id
            LEFT JOIN records b ON b.file_version_id=c.file_version_id AND b.kind='comment_bundle'
            GROUP BY c.id
            UNION ALL
            SELECT platform,target_id,substr(item_key,1,instr(item_key,':')-1),
                   substr(item_key,instr(item_key,':')+1),
                   coalesce(json_extract(payload_json,'$.is_pinned'),0),
                   coalesce(json_extract(payload_json,'$.has_up_reply'),0),
                   json_extract(payload_json,'$.fetched_at'),source_id,id,1
            FROM legacy_observations WHERE kind='comment'
        ), ranked AS (
            SELECT platform,target_id,carrier||':'||section_key AS item_key,observation,legacy,
                   max(is_pinned) OVER identity AS is_pinned,
                   max(has_up_reply) OVER identity AS has_up_reply,
                   row_number() OVER (identity ORDER BY carrier NOT IN ('','unknown') DESC,
                       julianday(fetched) DESC,carrier IN ('video','article') DESC,
                       legacy,seq DESC,observation DESC) AS priority
            FROM facts WINDOW identity AS (PARTITION BY platform,target_id,section_key)
        )
        SELECT platform,target_id,item_key,is_pinned,has_up_reply,observation,legacy
        FROM ranked WHERE priority=1
    """)


def reproject(store, db):
    """Run under the caller's exclusive lock and transaction. Never rewrite objects."""
    from .content import refresh_articles
    from .extract import extract_version

    if db.execute("SELECT 1 FROM meta WHERE key='contract_sha256' AND value<>?", (PREVIOUS,)).fetchone():
        raise ArchiveV2Error("Unrecognized catalogue contract. Check the archive version.")
    prepare_flags(db)
    rows = db.execute("""
        SELECT f.*,t.platform_uid FROM file_versions f JOIN targets t USING(platform,target_id)
        WHERE role IN ('video_metadata','comments','inline_image','profile_image','image')
           OR (role='subtitle' AND format IN ('srt','vtt'))
           OR relpath LIKE '%/dynamic.json' OR relpath GLOB 'profile/snapshots/*.json'
           OR relpath LIKE '%/article.json' OR relpath LIKE '%/article.md'
           OR relpath IN ('profile/profile.json','profile/collections.json')
        ORDER BY CASE WHEN role IN ('video_metadata','json') THEN 0 ELSE 1 END,f.id
    """).fetchall()
    for row in rows:
        role = classify_file(row["relpath"])[0]
        if role == row["role"] and role.endswith("image") and row["size"]:
            continue
        if _digest_file(store.blob_path(row["sha256"])) != row["sha256"]:
            raise ArchiveV2Error("Object checksum mismatch during contract upgrade")
        if role == "markdown":
            continue
        version = row["id"]
        old_comments = set(db.execute(
            "SELECT rpid,body,root_rpid,parent_rpid FROM comments WHERE file_version_id=?", (version,)
        ))
        old_records = list(db.execute(
            "SELECT kind,item_key,body FROM records WHERE file_version_id=?", (version,)
        ))
        if role != row["role"]:
            db.execute("UPDATE file_versions SET role=? WHERE id=?", (role, version))
        db.execute("DELETE FROM comments WHERE file_version_id=?", (version,))
        db.execute("DELETE FROM records WHERE file_version_id=?", (version,))
        extract_version(db, store=store, row=dict(row, role=role), source_root=store.root,
                        platform=row["platform"], target_id=row["target_id"],
                        target_uid=row["platform_uid"], strict=True)
        if old_comments and not old_comments.issubset(db.execute(
            "SELECT rpid,body,root_rpid,parent_rpid FROM comments WHERE file_version_id=?", (version,)
        )):
            raise ArchiveV2Error("Missing historical comments during contract upgrade")
        for kind, key, body in old_records:
            # These derived identities can change or cease to qualify under v0.2.2.
            if kind == "video" and db.execute(
                "SELECT 1 FROM records WHERE file_version_id=? AND kind='playlist' AND item_key=?",
                (version, key),
            ).fetchone():
                continue
            if kind == "image" and not row["size"]:
                continue
            if kind in {"collection", "comment_bundle"} and db.execute(
                "SELECT 1 FROM records WHERE file_version_id=? AND kind=?", (version, kind)
            ).fetchone():
                continue
            new = db.execute(
                "SELECT body FROM records WHERE file_version_id=? AND kind=? AND item_key=?",
                (version, kind, key),
            ).fetchone()
            if not new or (body and not new[0]):
                raise ArchiveV2Error(f"Missing historical {kind} during contract upgrade")
    refresh_articles(store, db)
    from .profile_history import refresh_fallback
    refresh_fallback(store, db)
    mark_current(db)
