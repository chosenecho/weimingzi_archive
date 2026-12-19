"""Observe inputs across SQLite backup, file staging and verification."""
from __future__ import annotations

import hashlib
import os
import uuid
import sqlite3
import stat
from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass
from pathlib import Path

from archive_common import sha256_file
from export_policy import POLICY_VERSION, sanitized_bytes, validate_file_path


@dataclass(frozen=True)
class SourceSnapshot:
    databases: dict[str, Path]
    files: dict[str, Path]
    metadata: dict
    source_hashes: dict | None = None

    def public_metadata(self, inventory_digest=None):
        # Keep the v2 manifest independent of local coordination details.
        result = {k: v for k, v in self.metadata.items() if k != "consistency"}
        if inventory_digest:
            files = result.pop("files", {})
            result.update(file_count=len(files), file_inventory_sha256=inventory_digest(files))
        return result


def backup_sqlite_readonly(source: Path, target: Path, timeout=5.0) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as src:
        backup_snapshot(src, target)


# SQLite and Python can simultaneously hold multiple copies during serialization.
MAX_BATCH_BYTES = 32 * 1024**2


def _snapshot_image(db):
    with db, closing(sqlite3.connect(":memory:")) as memory:
        db.execute("BEGIN")
        size = db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]
        if 0 < size <= MAX_BATCH_BYTES:
            db.backup(memory)
            db.commit()  # Release the source read lock before serializing or writing.
            image = memoryview(memory.serialize())
            if len(image) != size:
                raise RuntimeError("Incomplete SQLite backup")
            if not image[20]:  # Reserved page trailers may contain extension checksums.
                return image


def backup_snapshot(db, target, *, batch=False):
    """Batch writes to a fresh disposable snapshot. Never modify the source."""
    if batch and hasattr(sqlite3.Connection, "serialize"):
        try:
            image = _snapshot_image(db)
        except MemoryError:
            image = None
        if image is not None:
            # A fresh disk backup commits once. SQLite memory backups retain
            # the old change counter and version-valid-for (file format §1.3).
            major, minor, patch = sqlite3.sqlite_version_info
            version = (major * 1000000 + minor * 1000 + patch).to_bytes(4, "big")
            first = (1).to_bytes(4, "big")
            with target.open("xb") as out:
                out.writelines((image[:24], first, image[28:92], first, version, image[100:]))
            return
    with closing(sqlite3.connect(target)) as dst:
        db.backup(dst)


def create_snapshot(databases: dict[str, Path], files, dest: Path, lock=None, *, buffer=None, on_backup=None,
                    overlap_db=None, on_ready=None) -> SourceSnapshot:
    """Detect observed changes, without claiming a cross-source atomic transaction."""
    if dest.exists():
        if dest.name != "inputs" or dest.is_symlink() or not dest.is_dir():
            raise FileExistsError("Choose a fresh snapshot directory")
        dest.rename(dest.with_name("inputs.previous-" + uuid.uuid4().hex))
    dest.mkdir(parents=True)
    frozen_db, frozen_files, db_meta, file_meta = {}, {}, {}, {}
    observed, pending = {}, {}
    with lock if lock is not None else nullcontext(), ExitStack() as stack:
        connections = {}
        for name, path in databases.items():
            if not name.replace("_", "").isalnum():
                raise ValueError("Invalid database snapshot name")
            path = Path(path)
            identity = path.stat()
            db = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)))
            connections[name] = db, path, identity, db.execute("PRAGMA data_version").fetchone()

        def discover():
            return {k: v if isinstance(v, Path) else Path(v) for k, v in (files() if callable(files) else files).items()}

        selected = discover()

        def freeze():
            remaining = 16 * 1024**2
            for key, src in selected.items():
                validate_file_path(key)
                if not stat.S_ISREG(src.lstat().st_mode):
                    raise ValueError(f"Snapshot input is not a regular file: {key}")
                target = dest / "files" / key
                raw = src.read_bytes()
                observed[key] = hashlib.sha256(raw).hexdigest()
                data = sanitized_bytes(src, raw)
                if buffer is not None and len(data) <= remaining and (
                        len(Path(key).parts) == 5 or key.startswith("data/polished_raw/")):
                    pending[target] = data
                    remaining -= len(data)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                frozen_files[key] = target
                digest = observed[key] if data == raw else hashlib.sha256(data).hexdigest()
                file_meta[key] = {"sha256": digest, "bytes": len(data)}

        file_job = None
        for name, (db, *_) in connections.items():
            if name == overlap_db and selected:
                # Only the first file pass overlaps backup. Recheck all sources
                # after both finish, and join the worker on backup failure too.
                from concurrent.futures import ThreadPoolExecutor
                pool = stack.enter_context(ThreadPoolExecutor(4))
                file_job = pool.submit(freeze)
            target = dest / "db" / f"{name}.db"
            target.parent.mkdir(exist_ok=True)
            backup_snapshot(db, target, batch=name == overlap_db == "archive")
            if on_backup:
                on_backup(name, target)
            frozen_db[name] = target
            db_meta[name] = {"sha256": sha256_file(target)}
            if on_ready and name == overlap_db:
                on_ready(target, db_meta[name]["sha256"], selected)

        if file_job:
            file_job.result()
        else:
            freeze()

        if discover() != selected:
            raise RuntimeError("Input file set changed during snapshot")

        def verify(keys):
            for key in keys:
                src = selected[key]
                if src.is_symlink() or sha256_file(src) != observed[key]:
                    raise RuntimeError(f"File changed during snapshot: {key}")

        if file_job:
            # Four batches bound both queued work and concurrent hash buffers.
            keys = list(selected)
            list(pool.map(verify, (keys[i::4] for i in range(4))))
        else:
            verify(selected)
        for name, (db, path, identity, version) in connections.items():
            if not os.path.samestat(identity, path.stat()) or db.execute("PRAGMA data_version").fetchone() != version:
                raise RuntimeError(f"Database changed during snapshot: {name}")

    if buffer is not None:
        buffer.update(pending)
    return SourceSnapshot(frozen_db, frozen_files, dict(policy_version=POLICY_VERSION, databases=db_meta,
        files=file_meta, consistency="shared-lock" if lock is not None else "verified-observation"), observed)
