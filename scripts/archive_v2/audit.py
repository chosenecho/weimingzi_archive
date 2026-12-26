"""Read-only acceptance checks for an installed archive-v2 catalogue."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .snapshot import sanitize_value
from .store import ArchiveStore, ArchiveV2Error, canonical_json

DEFAULT_PROBES = ("未明子", "马克思", "哲学家", "主体性", "资本主义", "辩证法",
                  "精神分析", "黑格尔", "社会主义", "性的吗")


def _read_only(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _files(db):
    return {
        (f"{platform}/{target}/{path}", digest, size)
        for platform, target, path, digest, size in db.execute(
            "SELECT platform,target_id,relpath,sha256,size FROM file_versions"
        )
    }


def _records(db):
    # One history file can hold hundreds of profiles. Only subtitle keys were
    # intentionally replaced by path-based keys in the new extraction contract.
    for path, digest, kind, key, body in db.execute("""
        SELECT f.platform||'/'||f.target_id||'/'||f.relpath, f.sha256,
               r.kind, r.item_key, r.body
        FROM records r JOIN file_versions f ON f.id=r.file_version_id
    """):
        identity = (path, digest, kind, None if kind == "subtitle" else key)
        yield identity, (key, sha256(body.encode()).digest() if body else None)


def _comments(db, corrections=None):
    # Use the original file and carrier identity, never local SQLite row IDs.
    for row in db.execute("""
        SELECT f.platform,f.target_id,f.relpath,f.sha256,c.carrier_kind,c.rtype,
               c.oid,c.rpid,c.body,c.root_rpid,c.parent_rpid,c.payload_json
        FROM comments c JOIN file_versions f ON f.id=c.file_version_id
    """):
        digest = sha256(json.dumps(tuple(row), ensure_ascii=False).encode()).digest()
        if corrections is not None and row[4:7] == ("video", 1, ""):
            # Early sidecars used the path as a bundle key despite having a
            # numeric oid and rtype in each raw reply. Permit ONLY this repair.
            payload = json.loads(row[-1])
            oid = str(payload.get("oid", ""))
            inferred = payload.get("_archive_v2", {}).get("inferred", {})
            if (oid.isascii() and oid.isdigit() and payload.get("rtype") == 1
                    and "oid" not in inferred and inferred.get("type") == "adjacent-json"):
                inferred.update(type="comment", oid="comment")
                expected = (*row[:6], oid, *row[7:-1], canonical_json(payload))
                corrected = sha256(json.dumps(expected, ensure_ascii=False).encode()).digest()
                corrections[digest] = (corrected, ("/".join(row[:3]), row[3]), "video:1:" + oid)
        yield digest


def compare_history(db, baseline: Path, deltas: list[Path]) -> dict:
    """Compare old files without applying any old releases to this store."""
    with closing(_read_only(baseline)) as old:
        before = _files(old)
        records = dict(_records(old))
        original_count = len(records)
        corrections = {}
        comments = Counter(_comments(old, corrections))
        if len(records) != old.execute("SELECT count(*) FROM records").fetchone()[0]:
            raise ArchiveV2Error("Ambiguous baseline record identities")
    for path in deltas:
        manifest = json.loads(path.read_bytes())
        if manifest["release_type"] != "delta":
            raise ArchiveV2Error("Expected an archive-v2 delta manifest")
        before.update((f["path"], f["file_sha256"], f["file_size"])
                      for asset in manifest["assets"] for f in asset["files"])
    after = _files(db)
    comments.subtract(_comments(db))
    corrected = 0
    bundle_keys = {}
    for old_digest, (new_digest, source, new_key) in corrections.items():
        if comments[old_digest] > 0 and comments[new_digest] < 0:
            comments[old_digest] -= 1
            comments[new_digest] += 1
            corrected += 1
            bundle_keys.setdefault(source, set()).add(new_key)
    keys, bodies = Counter(), Counter()
    emptied = 0
    for identity, (key, body) in _records(db):
        previous = records.pop(identity, None)
        if (previous is None and identity[2] == "comment_bundle"
                and bundle_keys.get(identity[:2]) == {key}):
            previous = records.pop((*identity[:3], identity[0].split("/", 2)[2]), None)
        if previous is None:
            continue
        if previous[0] != key:
            keys[identity[2]] += 1
        if previous[1] != body:
            bodies[identity[2]] += 1
            emptied += body is None
    return dict(previous=len(before), previous_records=original_count, added=len(after - before),
                corrected_comment_oids=corrected,
                missing_or_changed_comments=sum((+comments).values()),
                missing_files=len(before - after), missing_records=len(records),
                emptied=emptied, changed_keys=dict(keys), changed_bodies=dict(bodies))


# The original SQLite export uses a composite comment identity. A single rpid
# can be present on several carriers.
LEGACY = {
    "comment": ("comments", "carrier_kind rtype oid rpid"),
    "video": ("videos", "video_id"),
    "dynamic": ("dynamics", "dynamic_id"),
    "article": ("articles", "cv_id"),
    "profile": ("profiles", "uid"),
    "profile_snapshot": ("profile_snapshots", "fetched_at"),
}


def compare_legacy(db, path: Path) -> dict:
    """Check each legacy payload against its original fields or public projection."""
    results = {}
    with closing(_read_only(path)) as source:
        for kind, (table, columns) in LEGACY.items():
            def identity(row):
                return tuple(str(row[k]) for k in ("target_id", *columns.split()))

            expected = {}
            for row in source.execute(f"SELECT * FROM {table}"):
                key = identity(row)
                if key in expected:
                    raise ArchiveV2Error(f"Duplicate original {kind} identity")
                expected[key] = row
            count = len(expected)
            changed = extra = 0
            for (payload,) in db.execute(
                "SELECT payload_json FROM legacy_observations WHERE kind=?", (kind,)
            ):
                item = json.loads(payload)
                row = expected.pop(identity(item), None)
                if row is None:
                    extra += 1
                    continue
                for field in row.keys():
                    value = row[field]
                    if field not in item or (item[field] != value and
                                             item[field] != sanitize_value(value)):
                        changed += 1
            results[kind] = dict(original=count, missing=len(expected),
                                 extra=extra, changed_fields=changed)
    return results


def check_search(store, db, probes) -> dict:
    # Comparing row counts alone cannot detect stale postings or a wrong body.
    docs = store.search_documents(db)
    expected = {row[:3]: row[3:] for row in docs}
    duplicates = len(docs) - len(expected)
    del docs
    hits = {word: set() for word in probes}
    stale = total = 0
    for row in db.execute("SELECT rowid,* FROM search_fts"):
        total += 1
        if expected.pop(tuple(row[1:4]), None) != tuple(row[4:]):
            stale += 1
        for word, ids in hits.items():
            if word in row["body"]:
                ids.add(row[0])
    mismatches = {}
    for word, ids in hits.items():
        query = 'body:"' + word.replace('"', '""') + '"'
        found = {row[0] for row in db.execute(
            "SELECT rowid FROM search_fts WHERE search_fts MATCH ?", (query,)
        )}
        if found != ids:
            mismatches[word] = dict(missing=len(ids-found), extra=len(found-ids))
    wrong_keys = db.execute("""
        SELECT count(*) FROM search_keys k LEFT JOIN search_fts f ON f.rowid=k.fts_rowid
        WHERE f.rowid IS NULL OR (k.target_id,k.kind,k.item_key) !=
                                  (f.target_id,f.kind,f.item_key)
    """).fetchone()[0]
    keys = db.execute("SELECT count(*) FROM search_keys").fetchone()[0]
    return dict(rows=total, probes=len(hits), mismatches=mismatches,
                stale=stale, missing=len(expected), duplicates=duplicates,
                wrong_keys=wrong_keys, key_count_difference=abs(total-keys))


def audit(store: ArchiveStore, *, baseline=None, deltas=(), legacy_db=None,
          catalog=None, github=False, expected_view=None, probes=DEFAULT_PROBES) -> dict[str, Any]:
    if (deltas and not baseline) or (github and not catalog):
        raise ArchiveV2Error("Deltas require --baseline and GitHub requires --catalog")
    # Literal comparisons must agree with SQLite's case-insensitive tokenizer.
    if any(len(w) < 3 or "\0" in w or w.lower() != w.upper()
           or not re.search(r"[\u3400-\u9fff]", w) for w in probes):
        raise ArchiveV2Error("Use Chinese search probes with at least three characters")
    failures = []
    report = {"failures": failures}
    with store.connection(read_only=True) as db:
        db.execute("BEGIN")
        from .contract import contract_current
        report["contract_current"] = contract_current(db)
        if not report["contract_current"]:
            failures.append("contract_upgrade_required")
        checks = [r[0] for r in db.execute("PRAGMA quick_check")]
        report["sqlite"] = checks
        if checks != ["ok"]:
            failures.append("sqlite")
        queries = {
            "foreign_keys": "SELECT count(*) FROM pragma_foreign_key_check",
            "unseen": """SELECT count(*) FROM file_versions f WHERE NOT EXISTS
                         (SELECT 1 FROM file_seen s WHERE s.file_version_id=f.id)""",
            "wrong_size": """SELECT count(*) FROM file_versions f JOIN blobs b
                             ON b.sha256=f.sha256 WHERE b.size!=f.size""",
            "extract_errors": """SELECT count(*) FROM file_versions
                                WHERE metadata_json LIKE '%extract_error%'""",
        }
        if report["contract_current"]:
            queries["missing_comment_flags"] = """
                SELECT count(*) FROM comments c LEFT JOIN comment_flags f ON c.id=f.comment_id
                WHERE f.comment_id IS NULL
            """
        for name in ("records", "comments"):
            queries[name + "_target"] = f"""
                SELECT count(*) FROM {name} r JOIN file_versions f ON f.id=r.file_version_id
                WHERE (r.platform,r.target_id)!=(f.platform,f.target_id)"""
        for name, sql in queries.items():
            report[name] = db.execute(sql).fetchone()[0]
            if report[name]:
                failures.append(name)
        report["file_versions"] = db.execute("SELECT count(*) FROM file_versions").fetchone()[0]
        report["records"] = dict(db.execute("SELECT kind,count(*) FROM records GROUP BY kind"))
        report["subtitles_without_text"] = db.execute("""
            SELECT count(*) FROM file_versions f WHERE role='subtitle' AND NOT EXISTS
            (SELECT 1 FROM records r WHERE r.file_version_id=f.id AND r.kind='subtitle'
             AND length(trim(r.body))>0)
        """).fetchone()[0]
        report["objects"] = store.verify_objects()
        if report["objects"]["failures"]:
            failures.append("objects")
        if report["contract_current"]:
            search = check_search(store, db, probes)
            report["search"] = search
            if any(v for k, v in search.items() if k not in ("rows", "probes")):
                failures.append("search")
        else:
            # The previous schema may lack the winner view used by current search.
            report["search"] = {"rows": db.execute("SELECT count(*) FROM search_keys").fetchone()[0],
                                "skipped": "contract_upgrade_required"}
        if baseline:
            history = compare_history(db, baseline, deltas)
            report["history"] = history
            if any(history[key] for key in (
                "missing_files", "missing_records", "emptied", "missing_or_changed_comments"
            )):
                failures.append("history")
        if legacy_db:
            legacy = compare_legacy(db, legacy_db)
            report["legacy"] = legacy
            if any(v for item in legacy.values() for k, v in item.items() if k != "original"):
                failures.append("legacy")
        if catalog:
            from .audit_catalog import check_catalog
            report["catalog"] = check_catalog(db, catalog, github)
            if report["catalog"]["errors"]:
                failures.append("catalog")
        if expected_view:
            from .release import store_view
            reference = json.loads(expected_view.read_bytes())
            current = store_view(store)
            diff = sorted(k for k in reference.keys() | current.keys()
                          if reference.get(k) != current.get(k))
            report["view_differences"] = diff
            if diff:
                failures.append("view")
    report["ok"] = not failures
    return report
