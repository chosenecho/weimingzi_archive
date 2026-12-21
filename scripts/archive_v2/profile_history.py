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
