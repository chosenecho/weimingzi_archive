"""Pinned upstream contract and transactional refresh of derived catalogue rows."""

import hashlib
from http.client import HTTPException
from pathlib import Path
import urllib.request

from .store import ArchiveV2Error, _digest_file, classify_file

VERSION = "v0.2.2"
COMMIT = "ec0b5a34364e8fd2d559f4d088c8063e2b3cd043"
DIGEST = "fbeb137d1435cb1ce7db23cf11fa41bfdf2ebad2e2df9ad0ced1818c7c821d41"
URL = "https://raw.githubusercontent.com/chosenecho/biliyt-archiver/main/DATA_CONTRACT.md"
MAX_BYTES = 2 * 1024 * 1024


def _check_document(stream):
    with stream:
        raw = stream.read(MAX_BYTES + 1)
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("Invalid contract size")
    digest = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
    return {"status": "ok" if digest == DIGEST else "changed", "sha256": digest}


def check_contract(upstream: Path, *, online=False):
    """Compare each source independently. Never leak file paths or HTTP diagnostics."""
    sources = {"local": lambda: (upstream / "DATA_CONTRACT.md").open("rb")}
    if online:
        sources["main"] = lambda: urllib.request.urlopen(URL, timeout=15)
    result = {"expected": VERSION, "commit": COMMIT, "sha256": DIGEST, "errors": []}
    for name, read in sources.items():
        try:
            result[name] = _check_document(read())
        except (OSError, HTTPException, ValueError):
            result[name] = {"status": "unavailable"}
        if result[name]["status"] != "ok":
            result["errors"].append("contract " + name + " " + result[name]["status"])
    return result


def contract_current(db):
    return bool(db.execute(
        "SELECT 1 FROM meta WHERE key='contract_sha256' AND value=?", (DIGEST,)
    ).fetchone())


def mark_current(db):
    db.execute("INSERT OR REPLACE INTO meta VALUES ('contract_sha256',?)", (DIGEST,))


def prepare_flags(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS comment_flags (
            comment_id INTEGER PRIMARY KEY REFERENCES comments(id) ON DELETE CASCADE,
            is_pinned INTEGER NOT NULL, has_up_reply INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE VIEW IF NOT EXISTS current_comment_flags AS
        WITH facts AS (
            SELECT platform,target_id,carrier_kind AS carrier,
                   rtype||':'||oid||':'||rpid AS section_key,is_pinned,has_up_reply
            FROM comments c JOIN comment_flags f ON f.comment_id=c.id
            UNION ALL
            SELECT platform,target_id,substr(item_key,1,instr(item_key,':')-1),
                   substr(item_key,instr(item_key,':')+1),
                   coalesce(json_extract(payload_json,'$.is_pinned'),0),
                   coalesce(json_extract(payload_json,'$.has_up_reply'),0)
            FROM legacy_observations WHERE kind='comment'
        ), resolved AS (
            SELECT platform,target_id,section_key,min(carrier) AS carrier
            FROM facts WHERE carrier NOT IN ('','unknown')
            GROUP BY platform,target_id,section_key HAVING count(DISTINCT carrier)=1
        )
        SELECT platform,target_id,
               (CASE WHEN f.carrier IN ('','unknown') THEN coalesce(r.carrier,f.carrier)
                     ELSE f.carrier END)||':'||section_key AS item_key,
               max(is_pinned) AS is_pinned,max(has_up_reply) AS has_up_reply
        FROM facts f LEFT JOIN resolved r USING(platform,target_id,section_key)
        GROUP BY platform,target_id,item_key
    """)


def ambiguous_keys(db):
    """Map untyped history keys to whether a unique explicit carrier supersedes them."""
    result = {}
    for platform, target in db.execute("SELECT platform,target_id FROM targets"):
        keys = [r[0] for r in db.execute("""
            SELECT carrier_kind||':'||rtype||':'||oid||':'||rpid FROM comments
            WHERE platform=? AND target_id=? AND carrier_kind IN ('','unknown')
        """, (platform, target))]
        for prefix in (":*", "unknown:*"):
            keys.extend(r[0] for r in db.execute("""
                SELECT item_key FROM legacy_observations
                WHERE platform=? AND target_id=? AND kind='comment' AND item_key GLOB ?
            """, (platform, target, prefix)))
        if not keys:
            continue
        candidates = {key.partition(":")[2]: set() for key in keys}
        for carrier, section in db.execute("""
            SELECT carrier_kind,rtype||':'||oid||':'||rpid FROM comments
            WHERE platform=? AND target_id=?
            UNION ALL
            SELECT substr(item_key,1,instr(item_key,':')-1),substr(item_key,instr(item_key,':')+1)
            FROM legacy_observations WHERE platform=? AND target_id=? AND kind='comment'
        """, (platform, target, platform, target)):
            if carrier not in ("", "unknown") and section in candidates:
                candidates[section].add(carrier)
        for key in keys:
            result[platform, target, key] = len(candidates[key.partition(":")[2]]) == 1
    return result


def reproject(store, db):
    """Run under the caller's exclusive lock and transaction. Never rewrite objects."""
    from .content import refresh_articles
    from .extract import extract_version

    if db.execute("SELECT 1 FROM meta WHERE key='contract_sha256'").fetchone():
        raise ArchiveV2Error("Unrecognized catalogue contract. Check the archive version.")
    prepare_flags(db)
    rows = db.execute("""
        SELECT f.*,t.platform_uid FROM file_versions f JOIN targets t USING(platform,target_id)
        WHERE role IN ('video_metadata','comments','inline_image','profile_image','image')
           OR (role='subtitle' AND format IN ('srt','vtt'))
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
    mark_current(db)
