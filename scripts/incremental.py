"""Merge incoming comments into a disposable projection using the published baseline."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from entity_index import comment_batches, comment_keys, content_digest, entity_key


@lru_cache(maxsize=1024)
def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, AttributeError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _merge_group(current, history):
    incoming = {row["rpid"]: row for row in current}
    latest = max(_timestamp(row["fetched_at"]) for row in current)
    newer = latest > max(_timestamp(row["fetched_at"]) for row in history)
    pinned = {row["rpid"] for row in current if row["is_pinned"] and _timestamp(row["fetched_at"]) == latest}
    changed = False
    replacements = []
    for old in history:
        rid = old["rpid"]
        row = incoming.pop(rid, None)
        merged = old
        if row and _timestamp(row["fetched_at"]) > _timestamp(old["fetched_at"]):
            merged = row.copy()
            if not (row["content"] or "").strip():
                merged["content"] = old["content"]
            changed |= merged["content"] != old["content"]

        # A partial crawl can omit the old pin. Only a newer explicit observation
        # of this reply or another pinned reply can displace it.
        pin = old["is_pinned"]
        if newer and (pinned or (row and _timestamp(row["fetched_at"]) == latest)):
            pin = int(rid in pinned)
        if pin != old["is_pinned"]:
            changed = True
        if pin != merged["is_pinned"]:
            merged = dict(merged, is_pinned=pin)
        if row is None or (merged != row and merged != dict(row, id=old["id"])):
            replacements.append(merged)

    for row in incoming.values():
        if row["is_pinned"] and (not newer or _timestamp(row["fetched_at"]) != latest):
            replacements.append(dict(row, is_pinned=0))
    return changed or bool(incoming), replacements


def merge_comments(db: sqlite3.Connection, published_db: Path, previous: dict) -> set[tuple[str, str, str]]:
    """Validate and merge only carriers present in the incoming snapshot."""
    keys = comment_keys(db, ())
    changed = set()
    with closing(sqlite3.connect(published_db.resolve().as_uri() + "?mode=ro", uri=True)) as baseline:
        baseline.execute("BEGIN")
        db.execute("SAVEPOINT merge_comments")
        try:
            old_batches = comment_batches(baseline, keys, selected=True)
            for key, current, _ in comment_batches(db, keys, selected=True):
                _, history, _ = next(old_batches)
                group, kind, oid = key
                name = entity_key(group, "comments", f"{kind}:{oid}")
                record = previous.get(name)
                if record is not None:
                    if content_digest(history) != record["content_sha256"]:
                        raise ValueError(f"Published comments digest mismatch: {name}")
                elif history:
                    raise ValueError(f"Published comments missing from catalog: {name}")
                if not history:
                    changed.add(key)
                    continue
                updated, replacements = _merge_group(current, history)
                if updated:
                    changed.add(key)
                if replacements:
                    # Local surrogate IDs can collide across independent snapshots.
                    fields = [field for field in current[0] if field != "id"]
                    columns = ",".join(fields)
                    params = ",".join(":" + field for field in fields)
                    db.executemany(f"INSERT OR REPLACE INTO comments ({columns}) VALUES ({params})", replacements)
        except BaseException:
            db.execute("ROLLBACK TO merge_comments")
            raise
        finally:
            db.execute("RELEASE merge_comments")
    return changed
