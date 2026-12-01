"""Single-pass input snapshot: read-only SQLite backups and sanitized file copies."""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path

from archive_common import sha256_file
from export_policy import POLICY_VERSION, sanitize_file, validate_file_path


@dataclass(frozen=True)
class SourceSnapshot:
    databases: dict[str, Path]
    files: dict[str, Path]
    metadata: dict


def create_snapshot(databases: dict[str, Path], files, dest: Path, lock=None) -> SourceSnapshot:
    """Copy SQLite databases (via online backup API) and sanitize input files once."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    frozen_db: dict[str, Path] = {}
    frozen_files: dict[str, Path] = {}
    db_meta: dict[str, dict] = {}
    file_meta: dict[str, dict] = {}

    with lock if lock is not None else nullcontext():
        selected = dict(files() if callable(files) else files)
        for name, path in databases.items():
            path = Path(path)
            if not path.is_file():
                raise FileNotFoundError(f"Missing database input: {name}")
            target = dest / "db" / f"{name}.db"
            target.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src_conn:
                with closing(sqlite3.connect(target)) as dst_conn:
                    src_conn.backup(dst_conn)
            frozen_db[name] = target
            db_meta[name] = {"sha256": sha256_file(target)}

        for key, source in selected.items():
            validate_file_path(key)
            src = Path(source)
            if src.is_symlink() or not src.is_file():
                raise ValueError(f"Snapshot input is not a regular file: {key}")
            target = dest / "files" / key
            sanitize_file(src, target)
            frozen_files[key] = target
            file_meta[key] = {"sha256": sha256_file(target), "bytes": target.stat().st_size}

    metadata = {"policy_version": POLICY_VERSION, "databases": db_meta, "files": file_meta}
    return SourceSnapshot(frozen_db, frozen_files, metadata)
