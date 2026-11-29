"""Freeze SQL and file inputs behind a single interface.

A caller-supplied shared lock must coordinate with upstream writers. It is held
through discovery, backups, file copies and validation. Without that protocol,
pre/post SQL logical digests and file digests detect observed races only; they
do not claim an atomic cross-database/filesystem transaction.
"""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import nullcontext, closing
from dataclasses import dataclass
from pathlib import Path

from export_policy import POLICY_VERSION, sanitize_file, validate_file_path


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sql_digest(conn: sqlite3.Connection) -> str:
    # iterdump observes a pinned read transaction and includes schema/content,
    # including WAL-visible changes rather than just the main DB file's mtime.
    h = hashlib.sha256()
    conn.execute("BEGIN")
    try:
        for line in conn.iterdump():
            h.update(line.encode("utf-8"))
            h.update(b"\n")
    finally:
        conn.rollback()
    return h.hexdigest()


@dataclass(frozen=True)
class SourceSnapshot:
    databases: dict[str, Path]
    files: dict[str, Path]
    metadata: dict


def create_snapshot(databases: dict[str, Path], files, dest: Path, lock=None) -> SourceSnapshot:
    """Copy inputs once; files may be a mapping or discovery callable.

    Keys in files are safe archive-relative paths; values and returned values
    are Paths. Callable discovery runs under lock. Existing inputs staging is
    preserved under a unique sibling name before a retry; other existing
    destination names are rejected.
    """
    if dest.exists():
        # Keep interrupted input evidence without silently mixing old/new files.
        # This is strictly the exact caller-selected staging directory.
        import uuid
        resolved = dest.resolve()
        if resolved == resolved.parent or resolved.name != "inputs":
            raise FileExistsError("Snapshot directory already exists; choose a fresh staging directory")
        previous = resolved.with_name("inputs.previous-" + uuid.uuid4().hex)
        resolved.rename(previous)
    dest.mkdir(parents=True)
    frozen_db, frozen_files, db_meta, file_meta = {}, {}, {}, {}
    connections = {}
    with lock if lock is not None else nullcontext():
        try:
            selected = dict(files() if callable(files) else files)
            source_state = {}
            for key, source in selected.items():
                validate_file_path(key)
                source = Path(source)
                if source.is_symlink() or not source.is_file():
                    raise ValueError(f"Snapshot input is not a regular file: {key}")
                stat = source.stat()
                source_state[key] = (stat.st_size, stat.st_mtime_ns, _sha(source))
            # Open all SQL inputs before any copying and record WAL-aware state.
            before = {}
            for name, path in databases.items():
                if not str(name).replace("_", "").isalnum():
                    raise ValueError("Database snapshot names must be simple identifiers")
                path = Path(path)
                if not path.is_file():
                    raise FileNotFoundError(f"Missing database input: {name}")
                conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
                connections[name] = conn
                before[name] = _sql_digest(conn)
                target = dest / "db" / (name + ".db")
                target.parent.mkdir(exist_ok=True)
                with closing(sqlite3.connect(target)) as backup:
                    conn.backup(backup)
                with closing(sqlite3.connect(target)) as check:
                    if _sql_digest(check) != before[name]:
                        raise RuntimeError(f"Database changed before backup: {name}")
                frozen_db[name] = target
            print(f"Snapshot staging estimate: {sum(v[0] for v in source_state.values()):,} file bytes plus SQL backups")
            for key, source in selected.items():
                target = dest / "files" / key
                sanitize_file(Path(source), target)
                frozen_files[key] = target
                file_meta[key] = {"sha256": _sha(target), "bytes": target.stat().st_size}
            for key, source in selected.items():
                source = Path(source)
                stat = source.stat()
                observed = (stat.st_size, stat.st_mtime_ns, _sha(source))
                if observed != source_state[key]:
                    raise RuntimeError(f"File changed during snapshot: {key}")
            if callable(files):
                after_files = dict(files())
                if set(after_files) != set(selected) or any(Path(after_files[k]) != Path(selected[k]) for k in selected):
                    raise RuntimeError("Input file set changed during snapshot")
            for name, conn in connections.items():
                if _sql_digest(conn) != before[name]:
                    raise RuntimeError(f"Database changed during snapshot: {name}")
                db_meta[name] = {"sha256": _sha(frozen_db[name]), "logical_sha256": before[name]}
        finally:
            for conn in connections.values():
                conn.close()
    metadata = {"policy_version": POLICY_VERSION, "consistency": "shared-lock" if lock is not None else "verified-observation", "databases": db_meta, "files": file_meta}
    return SourceSnapshot(frozen_db, frozen_files, metadata)
