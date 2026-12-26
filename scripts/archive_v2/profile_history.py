"""Export only public Bilibili statistics and index observations by capture time."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from typing import Any

from .store import ArchiveStore, ArchiveV2Error, canonical_json, validate_time


HISTORY_PATH = "profile/history/observations.json"
TARGET_ID = "bili_23191782"
METRICS = ("follower", "following", "archive_views", "likes")


def prepare_samples(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS profile_samples(
            platform TEXT, target_id TEXT, sample_key TEXT, snapshot_id TEXT,
            fetched_at TEXT, follower INTEGER, following INTEGER, archive_views INTEGER,
            likes INTEGER, file_version_id INTEGER REFERENCES file_versions(id),
            PRIMARY KEY(platform,target_id,sample_key)
        )
    """)


def sample(db, row, value):
    """Keep named historical samples distinct even when their times coincide."""
    from .extract import _dict, _integer, _string

    if not isinstance(value, dict):
        return
    named = row["relpath"].startswith("profile/snapshots/")
    identity = _string(value.get("snapshot_id")) if named else ""
    stamp = _string(value.get("fetched_at"))
    if (named and not identity) or not stamp or not (value.get("uid") or _dict(value.get("user_info")).get("mid")):
        return
    try:
        validate_time(stamp)
    except (ArchiveV2Error, ValueError):
        return
    relation, stats = _dict(value.get("relation_stat")), _dict(value.get("upstat"))
    values = [_integer(x) for x in (relation.get("follower"), relation.get("following"),
                                    _dict(stats.get("archive")).get("view"), stats.get("likes"))]
    key = "id:" + identity if named else canonical_json([stamp, *values])
    db.execute("""
        INSERT INTO profile_samples VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(platform,target_id,sample_key) DO UPDATE SET
            fetched_at=excluded.fetched_at,follower=excluded.follower,following=excluded.following,
            archive_views=excluded.archive_views,likes=excluded.likes,file_version_id=excluded.file_version_id
        WHERE julianday(excluded.fetched_at)>julianday(profile_samples.fetched_at)
    """, (row["platform"], row["target_id"], key, identity or None, stamp, *values, row["id"]))


def refresh_fallback(store, db):
    from .details import extract_profile
    from .extract import _load_json

    touched = set()
    for platform, target in db.execute("SELECT DISTINCT platform,target_id FROM profile_samples"):
        args = (platform, target)
        old = db.execute("""
            SELECT item_key,file_version_id FROM records WHERE platform=? AND target_id=?
            AND kind='profile' AND method='archive-v2/profile-fallback'
        """, args).fetchone()
        latest = db.execute("""
            SELECT f.* FROM profile_samples p JOIN file_versions f ON f.id=p.file_version_id
            WHERE p.platform=? AND p.target_id=? AND p.snapshot_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM records WHERE platform=p.platform AND target_id=p.target_id
                AND kind='profile' AND method!='archive-v2/profile-fallback')
            ORDER BY julianday(p.fetched_at) DESC,p.sample_key DESC LIMIT 1
        """, args).fetchone()
        if old and latest and old[1] == latest["id"]:
            continue
        if old:
            db.execute("DELETE FROM records WHERE file_version_id=? AND method='archive-v2/profile-fallback'",
                       (old[1],))
            touched.add((*args, "profile", old[0]))
        if latest:
            key = extract_profile(store, db, latest, _load_json(store, latest), fallback=True)
            touched.add((*args, "profile", key))
    return touched


def _observations(value: Any) -> list[dict[str, Any]]:
    """Validate the complete batch before creating a file or any records."""
    if not isinstance(value, list) or not value:
        raise ArchiveV2Error("Expected nonempty profile history")
    by_time = {}
    for item in value:
        if not isinstance(item, dict) or item.keys() != {
            "target_id",
            "fetched_at",
            *METRICS,
        }:
            raise ArchiveV2Error("Unexpected profile history fields")
        if item["target_id"] != TARGET_ID:
            raise ArchiveV2Error("Unexpected profile history target")
        stamp = item["fetched_at"]
        if not isinstance(stamp, str) or not stamp.isascii():
            raise ArchiveV2Error("Invalid profile history timestamp")
        try:
            # Keep the original key including its timezone and fractional seconds.
            validate_time(stamp)
        except (ArchiveV2Error, OverflowError):
            raise ArchiveV2Error("Invalid profile history timestamp") from None
        for field in METRICS:
            number = item[field]
            if number is not None and (type(number) is not int or number < 0):
                raise ArchiveV2Error(f"Invalid profile history metric {field}")
        if by_time.setdefault(stamp, item) != item:
            raise ArchiveV2Error("Conflicting observations at one profile timestamp")
    return [by_time[stamp] for stamp in sorted(by_time)]


def export_history(db_path: Path, directory: Path, target_id: str) -> int:
    """Write a deterministic, standalone JSON array and return its observation count."""
    if target_id != TARGET_ID:
        raise ArchiveV2Error("Unexpected profile history target")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT target_id, fetched_at, follower, following, archive_views, likes
            FROM profile_snapshots WHERE target_id=?
            """,
            (target_id,),
        )
        observations = _observations([dict(row) for row in rows])
    output = Path(directory) / HISTORY_PATH
    output.parent.mkdir(parents=True, exist_ok=True)
    raw = (canonical_json(observations) + "\n").encode("utf-8")
    if output.is_file() and output.read_bytes() == raw:
        return len(observations)
    handle = tempfile.NamedTemporaryFile(dir=output.parent, suffix=".tmp", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(raw)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return len(observations)


def extract_history(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> None:
    """Retain each unchanged sample once across successive cumulative exports."""
    if row["platform"] != "bilibili" or row["target_id"] != TARGET_ID:
        raise ArchiveV2Error("Unexpected profile history target")
    observations = _observations(value)
    existing = dict(
        connection.execute(
            """
        SELECT item_key, payload_json FROM records
        WHERE platform=? AND target_id=? AND kind='profile_snapshot'
        ORDER BY id
        """,
            (row["platform"], row["target_id"]),
        )
    )
    for item in observations:
        stamp = item["fetched_at"]
        if existing.get(stamp) == canonical_json(item):
            continue
        store.add_record(
            connection,
            row=row,
            kind="profile_snapshot",
            item_key=stamp,
            title="账号统计",
            body="\n".join(
                f"{key}: {item[key]}" for key in METRICS if item[key] is not None
            ),
            source_url="https://space.bilibili.com/23191782",
            published_at=stamp,
            payload=item,
            method="archive-v2/profile-history",
        )
