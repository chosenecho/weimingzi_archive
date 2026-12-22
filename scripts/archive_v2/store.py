"""SQLite catalogue and content-addressed files for archive format 2."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path, PurePosixPath
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from typing import Any, Iterable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None


FORMAT_VERSION = 2
TEMPORARY_SUFFIXES = (
    ".part",
    ".ytdl",
    ".tmp",
    ".lock",
    ".db-wal",
    ".db-shm",
)
MEDIA_SUFFIXES = {
    ".mp4",
    ".mkv",
    ".webm",
    ".flv",
    ".mov",
    ".avi",
    ".m4a",
    ".mkv",
    ".mp3",
    ".opus",
    ".ogg",
    ".mka",
    ".wav",
    ".flac",
    ".aac",
}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
SUBTITLE_SUFFIXES = {
    ".srt",
    ".vtt",
    ".ass",
    ".ssa",
    ".lrc",
    ".ttml",
    ".srv1",
    ".srv2",
    ".srv3",
    ".json3",
}
PRIVATE_DIRECTORIES = {
    ".biliyt",
    ".git",
    "__pycache__",
    "cookies",
    "tmp",
    "temp",
}
PRIVATE_FILENAMES = {
    "config.yaml",
    "config.yml",
    "config.json",
    "cookies.txt",
    "failed.jsonl",
    "last_run.json",
}
PRIVATE_SUFFIXES = {".pem", ".key", ".p12", ".pfx"}
ISO_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
BRACKET_ID_PATTERN = re.compile(r"\[([^\[\]]+)\](?:\.[^.]+)*$")


class ArchiveV2Error(RuntimeError):
    """The archive cannot be changed without losing or misordering data."""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def validate_time(value: str) -> str:
    if not ISO_PATTERN.fullmatch(value):
        raise ArchiveV2Error(f"Expected an ISO 8601 timestamp with a timezone: {value}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ArchiveV2Error(f"Invalid timestamp: {value}") from exc
    if parsed.tzinfo is None:
        raise ArchiveV2Error(f"Timestamp has no timezone: {value}")
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def normalize_relpath(value: str | PurePosixPath) -> str:
    path = PurePosixPath(str(value).replace("\\", "/"))
    if path.is_absolute() or any(part in {"..", ""} for part in path.parts):
        raise ArchiveV2Error(f"Unsafe relative path: {value}")
    text = path.as_posix()
    if text in {"", "."}:
        raise ArchiveV2Error("An archive file must have a relative path")
    return text


def extract_bracket_id(relpath: str) -> str:
    name = PurePosixPath(relpath).name
    for marker in (
        ".comments.json",
        ".comments.md",
        ".info.json",
        ".danmaku.xml",
    ):
        if name.endswith(marker):
            name = name[: -len(marker)]
            break
    else:
        name = PurePosixPath(name).stem
    match = BRACKET_ID_PATTERN.search(name)
    return match.group(1) if match else ""


def excluded_reason(relpath: str) -> str | None:
    path = PurePosixPath(relpath)
    lowered = relpath.lower()
    name = path.name.lower()
    if any(part.lower() in PRIVATE_DIRECTORIES for part in path.parts[:-1]):
        return "private-or-operational-directory"
    if name in PRIVATE_FILENAMES:
        return "configuration-or-operational-file"
    if any(name.endswith(suffix) for suffix in TEMPORARY_SUFFIXES):
        return "temporary-file"
    if any(lowered.endswith(suffix) for suffix in PRIVATE_SUFFIXES):
        return "credential-file"
    suffix = path.suffix.lower()
    if suffix in MEDIA_SUFFIXES:
        return "audio-or-video-not-distributed"
    return None


def classify_file(relpath: str) -> tuple[str, str, str]:
    """Return role, format, language for a delivered content file."""

    path = PurePosixPath(relpath)
    name = path.name
    lowered = name.lower()
    companion = path.parent.parent.name in {"articles", "dynamics"}
    standalone = path.parent.name == "comments"
    if (lowered.endswith(".comments.json")
            or (companion and lowered == "comments.json")
            or (standalone and path.suffix.lower() == ".json")):
        return "comments", "json", ""
    if (lowered.endswith(".comments.md")
            or (companion and lowered == "comments.md")
            or (standalone and re.fullmatch(r"\d+-.+\.md", lowered))):
        return "comment_markdown", "md", ""
    if lowered.endswith(".info.json"):
        return "video_metadata", "json", ""
    if lowered.endswith(".danmaku.xml"):
        return "danmaku", "xml", ""
    suffix = path.suffix.lower()
    if suffix in SUBTITLE_SUFFIXES:
        stem = name[: -len(path.suffix)]
        parts = stem.rsplit(".", 1)
        language = parts[-1] if len(parts) == 2 else ""
        return "subtitle", suffix[1:], language
    if suffix in IMAGE_SUFFIXES:
        if "profile/assets" in relpath:
            return "profile_image", suffix[1:], ""
        if "/images/" in f"/{relpath}":
            return "inline_image", suffix[1:], ""
        return "image", suffix[1:], ""
    if suffix == ".md":
        return "markdown", "md", ""
    if suffix == ".json":
        return "json", "json", ""
    if suffix in {".txt", ".html", ".htm"}:
        return "text", suffix[1:], ""
    return "unknown", suffix[1:] if suffix else "", ""


SCHEMA = """
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE targets (
    platform TEXT NOT NULL,
    target_id TEXT NOT NULL,
    platform_uid TEXT,
    metadata_json TEXT NOT NULL,
    PRIMARY KEY (platform, target_id)
);

CREATE TABLE deliveries (
    id INTEGER PRIMARY KEY,
    stream TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    delivery_key TEXT NOT NULL UNIQUE,
    source_kind TEXT NOT NULL,
    label TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    UNIQUE (stream, sequence)
);

CREATE TABLE blobs (
    sha256 TEXT PRIMARY KEY,
    size INTEGER NOT NULL CHECK (size >= 0)
);

CREATE TABLE file_versions (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relpath TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES blobs(sha256),
    size INTEGER NOT NULL CHECK (size >= 0),
    role TEXT NOT NULL,
    format TEXT NOT NULL,
    language TEXT NOT NULL,
    item_key TEXT NOT NULL,
    status TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    UNIQUE (platform, target_id, relpath, sha256),
    FOREIGN KEY (platform, target_id) REFERENCES targets(platform, target_id)
);

CREATE TABLE file_seen (
    file_version_id INTEGER NOT NULL REFERENCES file_versions(id),
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    source_path TEXT NOT NULL,
    PRIMARY KEY (file_version_id, delivery_id)
);

CREATE TABLE excluded_files (
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    platform TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relpath TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    reason TEXT NOT NULL,
    PRIMARY KEY (delivery_id, platform, target_id, relpath)
);

CREATE TABLE records (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    target_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_key TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    source_url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    file_version_id INTEGER NOT NULL REFERENCES file_versions(id),
    method TEXT NOT NULL,
    UNIQUE (file_version_id, kind, item_key)
);

CREATE TABLE comments (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    target_id TEXT NOT NULL,
    carrier_kind TEXT NOT NULL,
    rtype INTEGER NOT NULL,
    oid TEXT NOT NULL,
    rpid TEXT NOT NULL,
    root_rpid TEXT NOT NULL,
    parent_rpid TEXT NOT NULL,
    author_mid TEXT NOT NULL,
    author_name TEXT NOT NULL,
    is_up INTEGER NOT NULL CHECK (is_up IN (0, 1)),
    labels_json TEXT NOT NULL,
    body TEXT NOT NULL,
    like_count INTEGER,
    ctime INTEGER,
    payload_json TEXT NOT NULL,
    file_version_id INTEGER NOT NULL REFERENCES file_versions(id),
    inferred_json TEXT NOT NULL,
    UNIQUE (file_version_id, carrier_kind, rtype, oid, rpid)
);

CREATE TABLE legacy_sources (
    id INTEGER PRIMARY KEY,
    source_key TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    schema_version INTEGER,
    metadata_json TEXT NOT NULL
);

CREATE TABLE legacy_observations (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES legacy_sources(id),
    platform TEXT NOT NULL,
    target_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_key TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    source_url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE (source_id, platform, target_id, kind, item_key)
);

CREATE TABLE search_keys (
    target_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_key TEXT NOT NULL,
    fts_rowid INTEGER PRIMARY KEY,
    UNIQUE (target_id, kind, item_key)
);

CREATE TABLE projection_state (
    platform TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relpath TEXT NOT NULL,
    private_sha256 TEXT NOT NULL,
    public_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    policy_version INTEGER NOT NULL,
    PRIMARY KEY (platform, target_id, relpath)
);

CREATE TABLE applied_releases (
    tag TEXT PRIMARY KEY,
    release_type TEXT NOT NULL,
    base_tag TEXT NOT NULL,
    parent_tag TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE search_fts USING fts5(
    target_id,
    kind,
    item_key,
    title,
    body,
    source_url,
    published_at,
    local_path,
    tokenize='trigram'
);

CREATE INDEX file_versions_target_path ON file_versions(platform, target_id, relpath);
CREATE INDEX file_seen_delivery ON file_seen(delivery_id);
CREATE INDEX records_entity ON records(platform, target_id, kind, item_key);
CREATE INDEX comments_identity ON comments(platform, target_id, carrier_kind, rtype, oid, rpid);
CREATE INDEX comments_root ON comments(platform, target_id, carrier_kind, rtype, oid, root_rpid);
CREATE INDEX legacy_observations_entity ON legacy_observations(
    platform,target_id,kind,item_key
);
"""


@dataclass(frozen=True)
class InventoryFile:
    relpath: str
    source_path: Path
    size: int
    digest: str
    role: str
    format: str
    language: str
    item_key: str
    status: str

    def fingerprint_value(self) -> dict[str, Any]:
        # Preserve delivery identities from before companion classification.
        role = self.role
        if role in {"comments", "comment_markdown"}:
            path = PurePosixPath(self.relpath)
            if path.name.lower() == "comments.json" and path.parent.name != "comments":
                role = "json"
            elif role == "comment_markdown" and not path.name.lower().endswith(".comments.md"):
                role = "markdown"
        return {
            "path": self.relpath,
            "size": self.size,
            "sha256": self.digest,
            "role": role,
            "format": self.format,
            "language": self.language,
            "item_key": self.item_key,
            "status": self.status,
        }


def _walk_source(root: Path) -> Iterator[tuple[str, Path]]:
    root = root.resolve()
    if not root.is_dir():
        raise ArchiveV2Error(f"Source root is not a directory: {root}")
    for current, directories, names in os.walk(root, followlinks=False):
        directories.sort()
        names.sort()
        current_path = Path(current)
        kept: list[str] = []
        for directory in directories:
            candidate = current_path / directory
            if candidate.is_symlink():
                continue
            kept.append(directory)
        directories[:] = kept
        for name in names:
            path = current_path / name
            if path.is_symlink() or not path.is_file():
                continue
            relpath = normalize_relpath(path.relative_to(root).as_posix())
            yield relpath, path


def _digest_file(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _object_path(root: Path, digest: str) -> Path:
    return root / "objects" / digest[:2] / digest


def _copy_verified(source: Path, destination: Path, expected: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.stat().st_size != source.stat().st_size:
            raise ArchiveV2Error(f"Stored object has the wrong size: {destination}")
        if _digest_file(destination) != expected:
            raise ArchiveV2Error(f"Stored object failed verification: {destination}")
        return
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            with source.open("rb") as original:
                shutil.copyfileobj(original, handle, length=1024 * 1024)
            handle.flush()
            os.fsync(handle.fileno())
        if _digest_file(temp_path) != expected:
            raise ArchiveV2Error(f"Source changed while copying: {source}")
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


class ArchiveStore:
    """Mutable private archive store. Original objects are never rewritten."""

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root).resolve()
        self.database = self.root / "catalog.sqlite"
        if not self.database.is_file():
            raise ArchiveV2Error(
                f"No archive format 2 catalogue at {self.database}. Run init first."
            )
        with self.connection(read_only=True) as connection:
            row = connection.execute(
                "SELECT value FROM meta WHERE key='format_version'"
            ).fetchone()
            if row is None or int(row["value"]) != FORMAT_VERSION:
                raise ArchiveV2Error("Unsupported archive catalogue format")
            required = {
                "meta",
                "targets",
                "deliveries",
                "blobs",
                "file_versions",
                "file_seen",
                "excluded_files",
                "records",
                "comments",
                "legacy_sources",
                "legacy_observations",
                "search_keys",
                "projection_state",
                "applied_releases",
                "search_fts",
            }
            present = {
                item["name"]
                for item in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            missing = sorted(required - present)
            if missing:
                raise ArchiveV2Error(
                    "Archive catalogue is missing required tables: "
                    + ", ".join(missing)
                )

    @classmethod
    def initialize(cls, root: str | os.PathLike[str]) -> "ArchiveStore":
        target = Path(root).resolve()
        if target.exists() and any(target.iterdir()):
            raise ArchiveV2Error(f"Store directory is not empty: {target}")
        target.mkdir(parents=True, exist_ok=True)
        (target / "objects").mkdir()
        with closing(sqlite3.connect(target / "catalog.sqlite")) as connection:
            connection.executescript(SCHEMA)
            connection.execute(
                "INSERT INTO meta(key,value) VALUES('format_version',?)",
                (str(FORMAT_VERSION),),
            )
            connection.execute(
                "INSERT INTO meta(key,value) VALUES('created_at',?)", (utc_now(),)
            )
            connection.commit()
        return cls(target)

    def connection(self, *, read_only: bool = False) -> closing[sqlite3.Connection]:
        if read_only:
            connection = sqlite3.connect(
                self.database.resolve().as_uri() + "?mode=ro", uri=True
            )
        else:
            connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return closing(connection)

    @contextmanager
    def exclusive_lock(self) -> Iterator[None]:
        """Prevent catalogue writers and object quarantine from overlapping."""

        lock_path = self.root / ".write.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:  # pragma: no cover - Windows
                deadline = time.monotonic() + 300
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise ArchiveV2Error(
                                f"Timed out waiting for store writer lock: {lock_path}"
                            )
                        time.sleep(0.05)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    def blob_path(self, digest: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ArchiveV2Error(f"Invalid content digest: {digest}")
        return _object_path(self.root, digest)

    def ingest_tree(
        self,
        source_root: str | os.PathLike[str],
        **kwargs: Any,
    ) -> dict[str, Any]:
        with self.exclusive_lock():
            before = self._orphan_paths()
            try:
                return self._ingest_tree_locked(source_root, **kwargs)
            except Exception:
                for path in self._orphan_paths() - before:
                    path.unlink(missing_ok=True)
                raise

    def _orphan_paths(self) -> set[Path]:
        with self.connection(read_only=True) as connection:
            tracked = {
                row["sha256"] for row in connection.execute("SELECT sha256 FROM blobs")
            }
        return {
            path
            for path in (self.root / "objects").rglob("*")
            if path.is_file() and path.name not in tracked
        }

    def _ingest_tree_locked(
        self,
        source_root: str | os.PathLike[str],
        *,
        platform: str,
        target_id: str,
        delivery_key: str | None = None,
        idempotent_key_prefix: str | None = None,
        sequence: int,
        observed_at: str,
        source_kind: str = "upstream",
        label: str = "",
        target_uid: str | None = None,
        metadata: dict[str, Any] | None = None,
        omit_roles: Iterable[str] = (),
        update_search: bool = True,
    ) -> dict[str, Any]:
        if not platform or not target_id:
            raise ArchiveV2Error("platform and target_id are required")
        if bool(delivery_key) == bool(idempotent_key_prefix):
            raise ArchiveV2Error(
                "Provide exactly one of delivery_key or idempotent_key_prefix"
            )
        # Negative sequences are reserved for historical backfill: unique
        # files become available, while known later deliveries remain current.
        observed_at = validate_time(observed_at)
        root = Path(source_root).resolve()
        omitted_roles = set(omit_roles)
        inventory: list[InventoryFile] = []
        excluded: list[tuple[str, int, str]] = []
        for relpath, path in _walk_source(root):
            reason = excluded_reason(relpath)
            if reason:
                excluded.append((relpath, path.stat().st_size, reason))
                continue
            role, file_format, language = classify_file(relpath)
            if role in omitted_roles:
                excluded.append((relpath, path.stat().st_size, f"omitted-role:{role}"))
                continue
            size = path.stat().st_size
            digest = _digest_file(path)
            status = "ok"
            if size == 0:
                status = "empty"
            elif role == "video_metadata":
                try:
                    with path.open("r", encoding="utf-8-sig") as handle:
                        json.load(handle)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    status = "invalid-json"
            inventory.append(
                InventoryFile(
                    relpath=relpath,
                    source_path=path,
                    size=size,
                    digest=digest,
                    role=role,
                    format=file_format,
                    language=language,
                    item_key=extract_bracket_id(relpath),
                    status=status,
                )
            )
        fingerprint_payload = {
            "platform": platform,
            "target_id": target_id,
            "target_uid": target_uid,
            "files": [entry.fingerprint_value() for entry in inventory],
            "excluded": excluded,
        }
        fingerprint = sha256(canonical_json(fingerprint_payload).encode()).hexdigest()
        if idempotent_key_prefix is not None:
            delivery_key = idempotent_key_prefix + fingerprint
        assert delivery_key is not None
        delivery_metadata = canonical_json(metadata or {})

        with self.connection() as connection:
            existing = connection.execute(
                "SELECT * FROM deliveries WHERE delivery_key=?", (delivery_key,)
            ).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise ArchiveV2Error(
                        "A delivery key was reused with different files: "
                        + delivery_key
                    )
                return {
                    "delivery_id": existing["id"],
                    "delivery_key": delivery_key,
                    "files": len(inventory),
                    "excluded": len(excluded),
                    "new_file_versions": 0,
                    "new_records": 0,
                    "new_comments": 0,
                    "unchanged_delivery": True,
                }

            target = connection.execute(
                "SELECT platform_uid FROM targets WHERE platform=? AND target_id=?",
                (platform, target_id),
            ).fetchone()
            if target and target_uid is not None and target["platform_uid"] not in {
                None,
                target_uid,
            }:
                raise ArchiveV2Error("Target platform UID conflicts with the stored value")
            connection.execute(
                """
                INSERT INTO targets(platform,target_id,platform_uid,metadata_json)
                VALUES(?,?,?,?)
                ON CONFLICT(platform,target_id) DO UPDATE SET
                    platform_uid=coalesce(platform_uid,excluded.platform_uid)
                """,
                (platform, target_id, target_uid, "{}"),
            )

            # Copy every new object before committing catalogue references.
            for entry in inventory:
                destination = self.blob_path(entry.digest)
                _copy_verified(entry.source_path, destination, entry.digest)

            cursor = connection.execute(
                """
                INSERT INTO deliveries(
                    stream,sequence,delivery_key,source_kind,label,observed_at,
                    fingerprint,metadata_json
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    "archive",
                    sequence,
                    delivery_key,
                    source_kind,
                    label or delivery_key,
                    observed_at,
                    fingerprint,
                    delivery_metadata,
                ),
            )
            delivery_id = cursor.lastrowid
            for relpath, size, reason in excluded:
                connection.execute(
                    """
                    INSERT INTO excluded_files(
                        delivery_id,platform,target_id,relpath,size,reason
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (delivery_id, platform, target_id, relpath, size, reason),
                )

            inserted_versions = 0
            for entry in inventory:
                connection.execute(
                    "INSERT OR IGNORE INTO blobs(sha256,size) VALUES(?,?)",
                    (entry.digest, entry.size),
                )
                row = connection.execute(
                    """
                    SELECT id FROM file_versions
                    WHERE platform=? AND target_id=? AND relpath=? AND sha256=?
                    """,
                    (platform, target_id, entry.relpath, entry.digest),
                ).fetchone()
                if row:
                    version_id = row["id"]
                else:
                    cursor = connection.execute(
                        """
                        INSERT INTO file_versions(
                            platform,target_id,relpath,sha256,size,role,format,
                            language,item_key,status,metadata_json
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            platform,
                            target_id,
                            entry.relpath,
                            entry.digest,
                            entry.size,
                            entry.role,
                            entry.format,
                            entry.language,
                            entry.item_key,
                            entry.status,
                            "{}",
                        ),
                    )
                    version_id = cursor.lastrowid
                    inserted_versions += 1
                connection.execute(
                    """
                    INSERT OR IGNORE INTO file_seen(
                        file_version_id,delivery_id,source_path
                    ) VALUES(?,?,?)
                    """,
                    (version_id, delivery_id, entry.relpath),
                )

            new_records, new_comments = self._extract_delivery(
                connection,
                source_root=root,
                delivery_id=delivery_id,
                platform=platform,
                target_id=target_id,
                target_uid=target_uid,
                sequence=sequence,
                observed_at=observed_at,
            )
            if update_search:
                self.refresh_delivery_search(
                    connection, delivery_id, only_missing=sequence < 0
                )
            connection.commit()
            return {
                "delivery_id": delivery_id,
                "delivery_key": delivery_key,
                "files": len(inventory),
                "excluded": len(excluded),
                "new_file_versions": inserted_versions,
                "new_records": new_records,
                "new_comments": new_comments,
                "unchanged_delivery": False,
            }

    def _extract_delivery(
        self,
        connection: sqlite3.Connection,
        *,
        source_root: Path,
        delivery_id: int,
        platform: str,
        target_id: str,
        target_uid: str | None,
        sequence: int,
        observed_at: str,
    ) -> tuple[int, int]:
        from .extract import extract_version

        rows = list(
            connection.execute(
                """
                SELECT fv.* FROM file_versions fv
                JOIN file_seen fs ON fs.file_version_id=fv.id
                WHERE fs.delivery_id=?
                ORDER BY
                  CASE fv.role
                    WHEN 'video_metadata' THEN 0
                    WHEN 'json' THEN 1
                    WHEN 'markdown' THEN 2
                    WHEN 'comments' THEN 3
                    WHEN 'subtitle' THEN 4
                    WHEN 'text' THEN 5
                    ELSE 6
                  END,
                  fv.relpath
                """,
                (delivery_id,),
            )
        )
        before_records = connection.execute("SELECT count(*) FROM records").fetchone()[0]
        before_comments = connection.execute(
            "SELECT count(*) FROM comments"
        ).fetchone()[0]
        for row in rows:
            extract_version(
                connection,
                store=self,
                row=row,
                source_root=source_root,
                platform=platform,
                target_id=target_id,
                target_uid=target_uid,
            )
        after_records = connection.execute("SELECT count(*) FROM records").fetchone()[0]
        after_comments = connection.execute("SELECT count(*) FROM comments").fetchone()[0]
        return after_records - before_records, after_comments - before_comments

    def add_record(
        self,
        connection: sqlite3.Connection,
        *,
        row: sqlite3.Row,
        kind: str,
        item_key: str,
        title: str = "",
        body: str = "",
        source_url: str = "",
        published_at: str = "",
        payload: Any = None,
        method: str,
    ) -> bool:
        payload_json = canonical_json(payload if payload is not None else {})
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO records(
                platform,target_id,kind,item_key,title,body,source_url,
                published_at,payload_json,file_version_id,method
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                row["platform"],
                row["target_id"],
                kind,
                item_key,
                title,
                body,
                source_url,
                published_at,
                payload_json,
                row["id"],
                method,
            ),
        )
        return cursor.rowcount > 0

    def add_comment(
        self,
        connection: sqlite3.Connection,
        *,
        row: sqlite3.Row,
        carrier_kind: str,
        rtype: int,
        oid: str,
        rpid: str,
        root_rpid: str,
        parent_rpid: str,
        author_mid: str,
        author_name: str,
        is_up: bool,
        labels: Iterable[str],
        body: str,
        like_count: int | None,
        ctime: int | None,
        payload: Any,
        inferred: dict[str, Any] | None = None,
    ) -> bool:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO comments(
                platform,target_id,carrier_kind,rtype,oid,rpid,root_rpid,
                parent_rpid,author_mid,author_name,is_up,labels_json,body,
                like_count,ctime,payload_json,file_version_id,inferred_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                row["platform"],
                row["target_id"],
                carrier_kind,
                rtype,
                oid,
                rpid,
                root_rpid,
                parent_rpid,
                author_mid,
                author_name,
                int(is_up),
                canonical_json(sorted(set(labels))),
                body,
                like_count,
                ctime,
                canonical_json(payload),
                row["id"],
                canonical_json(inferred or {}),
            ),
        )
        return cursor.rowcount > 0

    def put_search_row(
        self,
        connection: sqlite3.Connection,
        *,
        target_id: str,
        kind: str,
        item_key: str,
        values: tuple[str, str, str, str, str, str, str, str] | None,
    ) -> None:
        """Replace one FTS document by its stable identity without a table scan."""

        existing = connection.execute(
            """
            SELECT fts_rowid FROM search_keys
            WHERE target_id=? AND kind=? AND item_key=?
            """,
            (target_id, kind, item_key),
        ).fetchone()
        if existing:
            rowid = existing["fts_rowid"]
            if values is not None:
                current = connection.execute(
                    """
                    SELECT target_id,kind,item_key,title,body,source_url,
                           published_at,local_path
                    FROM search_fts WHERE rowid=?
                    """,
                    (rowid,),
                ).fetchone()
                if current and tuple(current) == values:
                    return
            connection.execute("DELETE FROM search_fts WHERE rowid=?", (rowid,))
            connection.execute(
                "DELETE FROM search_keys WHERE fts_rowid=?", (rowid,)
            )
        if values is None:
            return
        rowid = connection.execute(
            "SELECT coalesce(max(fts_rowid),0)+1 FROM search_keys"
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO search_keys(target_id,kind,item_key,fts_rowid)
            VALUES(?,?,?,?)
            """,
            (target_id, kind, item_key, rowid),
        )
        connection.execute(
            "INSERT INTO search_fts(rowid, target_id,kind,item_key,title,body,"
            "source_url,published_at,local_path) VALUES(?,?,?,?,?,?,?,?,?)",
            (rowid, *values),
        )

    @staticmethod
    def _repair_comment_links(connection: sqlite3.Connection) -> int:
        """Align installed observations with the current root and parent rules."""
        if connection.execute(
            "SELECT 1 FROM meta WHERE key='comment_links_repaired'"
        ).fetchone():
            return 0
        updates = []
        for row in connection.execute(
            "SELECT id,rpid,root_rpid,parent_rpid,payload_json FROM comments"
        ):
            item = json.loads(row["payload_json"])
            root = str(item.get("root") or item.get("root_rpid") or "")
            parent = str(item.get("parent") or item.get("parent_rpid") or "")
            if parent in {"", "0"}:
                parent = row["parent_rpid"]
            if root in {"", "0"}:
                root = row["root_rpid"]
                if root == "0" and not parent:
                    root = row["rpid"]
            if (root, parent) != (row["root_rpid"], row["parent_rpid"]):
                updates.append((root, parent, row["id"]))
        connection.executemany(
            "UPDATE comments SET root_rpid=?,parent_rpid=? WHERE id=?", updates
        )
        connection.execute("INSERT INTO meta(key,value) VALUES('comment_links_repaired','1')")
        return len(updates)

    def repair_comment_indexes(self) -> dict[str, int]:
        """Reclassify pre-fix companions and index every historical JSON version."""
        from .extract import _load_json, extract_comments

        stats = {"reclassified": 0, "json_versions": 0, "new_comments": 0,
                 "restored_bodies": 0, "search_keys": 0}
        with self.exclusive_lock(), self.connection() as connection:
            stats["repaired_links"] = self._repair_comment_links(connection)
            # Older exports stored plain text in content. Keep repeated checks
            # cheap without reading the full history of large JSON payloads.
            connection.execute(
                "CREATE INDEX IF NOT EXISTS comments_empty_body ON comments(id) WHERE body=''"
            )
            updates = []
            keys = set()
            for row in connection.execute(
                "SELECT id,platform,target_id,carrier_kind,rtype,oid,rpid,payload_json "
                "FROM comments WHERE body=''"
            ):
                content = json.loads(row["payload_json"]).get("content")
                if isinstance(content, str) and content:
                    updates.append((content, row["id"]))
                    key = f"{row['carrier_kind']}:{row['rtype']}:{row['oid']}:{row['rpid']}"
                    keys.add((row["platform"], row["target_id"], key))
            if updates:
                connection.executemany("UPDATE comments SET body=? WHERE id=?", updates)
                stats["restored_bodies"] = len(updates)
            versions = connection.execute(
                """
                SELECT fv.*, t.platform_uid FROM file_versions fv
                JOIN targets t USING(platform,target_id)
                WHERE (role='json' AND relpath LIKE '%/comments.json')
                   OR (role='markdown' AND
                      (relpath LIKE '%/comments.md' OR relpath LIKE 'comments/%.md'
                       OR relpath LIKE '%/comments/%.md'))
                ORDER BY fv.id
                """
            ).fetchall()
            first_id = connection.execute(
                "SELECT coalesce(max(id),0) FROM comments"
            ).fetchone()[0]
            documents = []
            for row in versions:
                role, _, _ = classify_file(row["relpath"])
                if role not in {"comments", "comment_markdown"}:
                    continue
                connection.execute(
                    "UPDATE file_versions SET role=? WHERE id=?", (role, row["id"])
                )
                stats["reclassified"] += 1
                if role == "comment_markdown":
                    # Standalone Markdown used to be indexed a second time as a document.
                    deleted = connection.execute(
                        "DELETE FROM records WHERE file_version_id=? AND kind='document' "
                        "AND method='archive-v2/markdown'", (row["id"],)
                    )
                    if deleted.rowcount:
                        documents.append((row["platform"], row["target_id"], "document", row["relpath"]))
                    continue
                stats["json_versions"] += 1
                stats["new_comments"] += extract_comments(
                    self, connection, row, _load_json(self, row), target_uid=row["platform_uid"]
                )
            self.refresh_search_keys(connection, record_keys=documents, comment_keys=keys)
            stats["search_keys"] = len(keys)
            if stats["new_comments"]:
                stats["search_keys"] += self._index_repaired_comments(connection, first_id)
            if updates or stats["new_comments"]:
                # The original baseline has stale FTS postings. Regenerate the
                # inverted index once from the repaired documents, keeping IDs.
                connection.execute("INSERT INTO search_fts(search_fts) VALUES('rebuild')")
                connection.execute("INSERT INTO search_fts(search_fts) VALUES('integrity-check')")
            connection.commit()
        return stats

    @staticmethod
    def _index_repaired_comments(connection: sqlite3.Connection, first_id: int) -> int:
        # Keep only narrow identities in temporary storage. A newer delta can
        # already be indexed, so choose the winner across all observations.
        connection.execute(
            """
            CREATE TEMP TABLE repaired AS
            WITH touched AS (
              SELECT DISTINCT platform,target_id,carrier_kind,rtype,oid,rpid
              FROM comments WHERE id>?
            )
            SELECT t.target_id, t.carrier_kind||':'||t.rtype||':'||t.oid||':'||t.rpid AS item_key,
              (SELECT c.id FROM comments c
               JOIN file_seen fs ON fs.file_version_id=c.file_version_id
               JOIN deliveries d ON d.id=fs.delivery_id
               WHERE c.platform=t.platform AND c.target_id=t.target_id
                 AND c.carrier_kind=t.carrier_kind AND c.rtype=t.rtype
                 AND c.oid=t.oid AND c.rpid=t.rpid
               GROUP BY c.id
               ORDER BY max(d.sequence) DESC, max(d.observed_at) DESC, c.id DESC
               LIMIT 1) AS winner
            FROM touched t
            """,
            (first_id,),
        )
        connection.execute(
            """
            DELETE FROM search_fts WHERE rowid IN (
              SELECT k.fts_rowid FROM repaired r JOIN search_keys k
              ON k.target_id=r.target_id AND k.kind='comment' AND k.item_key=r.item_key
            )
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO search_keys(target_id,kind,item_key)
            SELECT target_id,'comment',item_key FROM repaired
            """
        )
        inserted = connection.execute(
            """
            INSERT INTO search_fts(rowid,target_id,kind,item_key,title,body,source_url,
                                   published_at,local_path)
            SELECT k.fts_rowid,r.target_id,'comment',r.item_key,'',c.body,'','',fv.relpath
            FROM repaired r JOIN search_keys k
              ON k.target_id=r.target_id AND k.kind='comment' AND k.item_key=r.item_key
            JOIN comments c ON c.id=r.winner
            JOIN file_versions fv ON fv.id=c.file_version_id
            """
        )
        return inserted.rowcount

    def rebuild_search(self, connection: sqlite3.Connection) -> None:
        connection.execute("DELETE FROM search_fts")
        connection.execute("DELETE FROM search_keys")
        rows: list[tuple[str, str, str, str, str, str, str, str]] = []
        identities: set[tuple[str, str, str, str]] = set()
        records = connection.execute(
            """
            SELECT * FROM (
              SELECT r.platform,r.target_id,r.kind,r.item_key,r.title,r.body,r.source_url,
                     r.published_at,fv.relpath,
                ROW_NUMBER() OVER (
                  PARTITION BY r.platform,r.target_id,r.kind,r.item_key
                  ORDER BY max(d.sequence) DESC, max(d.observed_at) DESC, r.id DESC
                ) AS rank
              FROM records r
              JOIN file_versions fv ON fv.id=r.file_version_id
              JOIN file_seen fs ON fs.file_version_id=fv.id
              JOIN deliveries d ON d.id=fs.delivery_id
              GROUP BY r.id
            ) WHERE rank=1
            """
        )
        for record in records:
            rows.append(
                (
                    record["target_id"],
                    record["kind"],
                    record["item_key"],
                    record["title"],
                    record["body"],
                    record["source_url"],
                    record["published_at"],
                    record["relpath"],
                )
            )
            identities.add(
                (
                    record["platform"],
                    record["target_id"],
                    record["kind"],
                    record["item_key"],
                )
            )
        comments = connection.execute(
            """
            SELECT * FROM (
              SELECT c.platform,c.target_id,c.carrier_kind,c.rtype,c.oid,c.rpid,c.body,fv.relpath,
                ROW_NUMBER() OVER (
                  PARTITION BY c.platform,c.target_id,c.carrier_kind,
                               c.rtype,c.oid,c.rpid
                  ORDER BY max(d.sequence) DESC, max(d.observed_at) DESC, c.id DESC
                ) AS rank
              FROM comments c
              JOIN file_versions fv ON fv.id=c.file_version_id
              JOIN file_seen fs ON fs.file_version_id=fv.id
              JOIN deliveries d ON d.id=fs.delivery_id
              GROUP BY c.id
            ) WHERE rank=1
            """
        )
        for comment in comments:
            item_key = (
                f"{comment['carrier_kind']}:{comment['rtype']}:"
                f"{comment['oid']}:{comment['rpid']}"
            )
            rows.append(
                (
                    comment["target_id"],
                    "comment",
                    item_key,
                    "",
                    comment["body"],
                    "",
                    "",
                    comment["relpath"],
                )
            )
            identities.add(
                (comment["platform"], comment["target_id"], "comment", item_key)
            )
        legacy = connection.execute(
            """
            SELECT * FROM (
              SELECT lo.platform,lo.target_id,lo.kind,lo.item_key,lo.title,lo.body,
                     lo.source_url,lo.published_at,lo.source_id,
                ROW_NUMBER() OVER (
                  PARTITION BY lo.platform,lo.target_id,lo.kind,lo.item_key
                  ORDER BY lo.source_id DESC,lo.id DESC
                ) AS rank
              FROM legacy_observations lo
              WHERE lo.kind!='profile_snapshot'
            ) WHERE rank=1
            """
        )
        for item in legacy:
            identity = (
                item["platform"],
                item["target_id"],
                item["kind"],
                item["item_key"],
            )
            if identity in identities:
                continue
            result_kind = item["kind"]
            rows.append(
                (
                    item["target_id"],
                    result_kind,
                    item["item_key"],
                    "" if result_kind == "comment" else item["title"],
                    item["body"],
                    "" if result_kind == "comment" else item["source_url"],
                    "" if result_kind == "comment" else item["published_at"],
                    f"legacy-db:{item['source_id']}",
                )
            )
            identities.add(identity)
        if not rows:
            return
        connection.executemany(
            """
            INSERT INTO search_keys(target_id,kind,item_key,fts_rowid)
            VALUES(?,?,?,?)
            """,
            (
                (row[0], row[1], row[2], index)
                for index, row in enumerate(rows, start=1)
            ),
        )
        connection.executemany(
            """
            INSERT INTO search_fts(
                rowid,target_id,kind,item_key,title,body,source_url,
                published_at,local_path
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                (index, *row)
                for index, row in enumerate(rows, start=1)
            ),
        )

    def refresh_delivery_search(
        self,
        connection: sqlite3.Connection,
        delivery_id: int,
        *,
        only_missing: bool = False,
    ) -> None:
        """Refresh only entities whose files or legacy facts were touched."""

        record_keys = {
            (row["platform"], row["target_id"], row["kind"], row["item_key"])
            for row in connection.execute(
                """
                SELECT DISTINCT r.platform,r.target_id,r.kind,r.item_key
                FROM records r
                JOIN file_seen fs ON fs.file_version_id=r.file_version_id
                WHERE fs.delivery_id=?
                  AND (
                    SELECT count(*) FROM file_seen first_seen
                    WHERE first_seen.file_version_id=r.file_version_id
                  )=1
                """,
                (delivery_id,),
            )
        }
        comment_keys = {
            (
                row["platform"],
                row["target_id"],
                f"{row['carrier_kind']}:{row['rtype']}:"
                f"{row['oid']}:{row['rpid']}",
            )
            for row in connection.execute(
                """
                SELECT DISTINCT c.platform,c.target_id,c.carrier_kind,c.rtype,
                                c.oid,c.rpid
                FROM comments c
                JOIN file_seen fs ON fs.file_version_id=c.file_version_id
                WHERE fs.delivery_id=?
                  AND (
                    SELECT count(*) FROM file_seen first_seen
                    WHERE first_seen.file_version_id=c.file_version_id
                  )=1
                """,
                (delivery_id,),
            )
        }
        if only_missing:
            existing = {
                (row["target_id"], row["kind"], row["item_key"])
                for row in connection.execute(
                    "SELECT target_id,kind,item_key FROM search_fts"
                )
            }
            record_keys = {
                key for key in record_keys if (key[1], key[2], key[3]) not in existing
            }
            comment_keys = {
                key
                for key in comment_keys
                if (key[1], "comment", key[2]) not in existing
            }
        self.refresh_search_keys(
            connection, record_keys=record_keys, comment_keys=comment_keys
        )

    def refresh_search_keys(
        self,
        connection: sqlite3.Connection,
        *,
        record_keys: Iterable[tuple[str, str, str, str]] = (),
        comment_keys: Iterable[tuple[str, str, str]] = (),
    ) -> None:
        for platform, target_id, kind, item_key in set(record_keys):
            record = connection.execute(
                """
                SELECT r.*, fv.relpath
                FROM records r
                JOIN file_versions fv ON fv.id=r.file_version_id
                JOIN file_seen fs ON fs.file_version_id=fv.id
                JOIN deliveries d ON d.id=fs.delivery_id
                WHERE r.platform=? AND r.target_id=? AND r.kind=? AND r.item_key=?
                GROUP BY r.id
                ORDER BY max(d.sequence) DESC, max(d.observed_at) DESC, r.id DESC
                LIMIT 1
                """,
                (platform, target_id, kind, item_key),
            ).fetchone()
            if record:
                values = (
                        record["target_id"],
                        record["kind"],
                        record["item_key"],
                        record["title"],
                        record["body"],
                        record["source_url"],
                        record["published_at"],
                        record["relpath"],
                )
                self.put_search_row(
                    connection,
                    target_id=target_id,
                    kind=kind,
                    item_key=item_key,
                    values=values,
                )
                continue
            legacy = connection.execute(
                """
                SELECT * FROM legacy_observations
                WHERE platform=? AND target_id=? AND kind=? AND item_key=?
                ORDER BY source_id DESC,id DESC LIMIT 1
                """,
                (platform, target_id, kind, item_key),
            ).fetchone()
            if legacy and kind != "profile_snapshot":
                values = (
                        legacy["target_id"],
                        kind,
                        legacy["item_key"],
                        legacy["title"],
                        legacy["body"],
                        legacy["source_url"],
                        legacy["published_at"],
                        f"legacy-db:{legacy['source_id']}",
                )
                self.put_search_row(
                    connection,
                    target_id=target_id,
                    kind=kind,
                    item_key=item_key,
                    values=values,
                )
            else:
                self.put_search_row(
                    connection,
                    target_id=target_id,
                    kind=kind,
                    item_key=item_key,
                    values=None,
                )
        for platform, target_id, item_key in set(comment_keys):
            carrier_kind, rtype, oid, rpid = item_key.split(":", 3)
            comment = connection.execute(
                """
                SELECT c.target_id,c.body,fv.relpath
                FROM comments c
                JOIN file_versions fv ON fv.id=c.file_version_id
                JOIN file_seen fs ON fs.file_version_id=fv.id
                JOIN deliveries d ON d.id=fs.delivery_id
                WHERE c.platform=? AND c.target_id=?
                  AND c.carrier_kind=? AND c.rtype=? AND c.oid=? AND c.rpid=?
                GROUP BY c.id
                ORDER BY max(d.sequence) DESC, max(d.observed_at) DESC, c.id DESC
                LIMIT 1
                """,
                (
                    platform,
                    target_id,
                    carrier_kind,
                    int(rtype),
                    oid,
                    rpid,
                ),
            ).fetchone()
            if comment:
                values = (
                        comment["target_id"],
                        "comment",
                        item_key,
                        "",
                        comment["body"],
                        "",
                        "",
                        comment["relpath"],
                )
                self.put_search_row(
                    connection,
                    target_id=target_id,
                    kind="comment",
                    item_key=item_key,
                    values=values,
                )
                continue
            legacy = connection.execute(
                """
                SELECT * FROM legacy_observations
                WHERE platform=? AND target_id=? AND kind='comment' AND item_key=?
                ORDER BY source_id DESC,id DESC LIMIT 1
                """,
                (platform, target_id, item_key),
            ).fetchone()
            if legacy:
                values = (
                        legacy["target_id"],
                        "comment",
                        legacy["item_key"],
                        "",
                        legacy["body"],
                        "",
                        "",
                        f"legacy-db:{legacy['source_id']}",
                )
            else:
                values = None
            self.put_search_row(
                connection,
                target_id=target_id,
                kind="comment",
                item_key=item_key,
                values=values,
                )
    def current_file_versions(
        self,
        *,
        platform: str | None = None,
        target_id: str | None = None,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if platform is not None:
            clauses.append("platform=?")
            parameters.append(platform)
        if target_id is not None:
            clauses.append("target_id=?")
            parameters.append(target_id)
        where = " AND ".join(clauses)
        with self.connection(read_only=True) as connection:
            return list(
                connection.execute(
                    f"""
                    SELECT * FROM (
                      SELECT fv.*, max(d.sequence) AS sequence,
                             max(d.observed_at) AS latest_observed_at,
                             ROW_NUMBER() OVER (
                               PARTITION BY fv.platform,fv.target_id,fv.relpath
                               ORDER BY max(d.sequence) DESC,
                                        max(d.observed_at) DESC, fv.id DESC
                             ) AS current_rank
                      FROM file_versions fv
                      JOIN file_seen fs ON fs.file_version_id=fv.id
                      JOIN deliveries d ON d.id=fs.delivery_id
                      GROUP BY fv.id
                    ) AS selected
                    WHERE current_rank=1 {(' AND ' + where) if where else ''}
                    ORDER BY platform,target_id,relpath
                    """,
                    parameters,
                )
            )

    def search(self, query: str, *, limit: int = 50) -> list[sqlite3.Row]:
        with self.connection(read_only=True) as connection:
            return list(
                connection.execute(
                    """
                    SELECT target_id,kind,item_key,title,
                           snippet(search_fts, 4, '[', ']', '…', 16) AS snippet,
                           source_url,published_at,local_path
                    FROM search_fts
                    WHERE search_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (query, limit),
                )
            )

    def stats(self) -> dict[str, int]:
        with self.connection(read_only=True) as connection:
            names = (
                "targets",
                "deliveries",
                "blobs",
                "file_versions",
                "excluded_files",
                "records",
                "comments",
                "legacy_sources",
                "legacy_observations",
            )
            return {
                name: connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                for name in names
            }

    def next_sequence(self) -> int:
        with self.connection(read_only=True) as connection:
            value = connection.execute(
                "SELECT coalesce(max(sequence), -1) + 1 FROM deliveries"
            ).fetchone()[0]
            return int(value)

    def object_audit(self) -> dict[str, Any]:
        """Report catalogue objects and every file not registered by it."""

        with self.connection(read_only=True) as connection:
            tracked = {
                row["sha256"]: int(row["size"])
                for row in connection.execute("SELECT sha256,size FROM blobs")
            }
        orphans: list[dict[str, Any]] = []
        for path in sorted((self.root / "objects").rglob("*")):
            if not path.is_file() and not path.is_symlink():
                continue
            relative = path.relative_to(self.root).as_posix()
            if path.is_symlink():
                orphans.append(
                    {
                        "relative_path": relative,
                        "declared_digest": path.name,
                        "actual_sha256": None,
                        "size": path.lstat().st_size,
                        "kind": "symlink",
                    }
                )
                continue
            if path.name in tracked:
                continue
            orphans.append(
                {
                    "relative_path": relative,
                    "declared_digest": path.name,
                    "actual_sha256": _digest_file(path),
                    "size": path.stat().st_size,
                    "kind": "unreferenced",
                }
            )
        return {"tracked": len(tracked), "orphans": orphans}

    def verify_objects(self) -> dict[str, int | list[str]]:
        failures: list[str] = []
        expected: set[str] = set()
        with self.connection(read_only=True) as connection:
            for row in connection.execute("SELECT sha256,size FROM blobs"):
                digest = row["sha256"]
                expected.add(digest)
                path = self.blob_path(digest)
                if not path.is_file():
                    failures.append(f"missing:{digest}")
                elif path.stat().st_size != row["size"]:
                    failures.append(f"size:{digest}")
                elif _digest_file(path) != digest:
                    failures.append(f"digest:{digest}")
        actual = {
            path.name
            for path in (self.root / "objects").glob("*/*")
            if path.is_file()
        }
        for digest in sorted(actual - expected):
            failures.append(f"untracked:{digest}")
        return {"checked": len(expected), "failures": failures}


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def quarantine_unreferenced_objects(
    store: ArchiveStore,
    destination: str | os.PathLike[str],
    report_path: str | os.PathLike[str],
) -> dict[str, Any]:
    """Move objects absent from ``blobs`` into an isolated evidence directory.

    The destination and report are written before source objects are removed.
    Referenced objects with any verification failure stop the operation.
    """

    target = Path(destination).resolve()
    report = Path(report_path).resolve()
    if target == store.root or store.root in target.parents:
        raise ArchiveV2Error("Quarantine destination must be outside the store")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ArchiveV2Error(f"Quarantine destination is not empty: {target}")
    if report.exists() and report.is_file():
        raise ArchiveV2Error(f"Quarantine report already exists: {report}")
    with store.exclusive_lock():
        verification = store.verify_objects()
        tracked_failures = [
            failure
            for failure in verification["failures"]
            if not failure.startswith("untracked:")
        ]
        if tracked_failures:
            raise ArchiveV2Error(
                "Refusing to quarantine while tracked objects fail verification: "
                + ", ".join(tracked_failures[:5])
            )
        audit = store.object_audit()
        unsupported = [
            item["relative_path"]
            for item in audit["orphans"]
            if item["kind"] != "unreferenced"
        ]
        if unsupported:
            raise ArchiveV2Error(
                "Symbolic links require manual inspection: "
                + ", ".join(unsupported[:5])
            )
        target.mkdir(parents=True, exist_ok=True)
        for item in audit["orphans"]:
            item["status"] = "pending"
        state: dict[str, Any] = {
            "format": "weimingzi-archive-v2-orphan-quarantine",
            "format_version": FORMAT_VERSION,
            "store": str(store.root),
            "tracked_objects": audit["tracked"],
            "objects": audit["orphans"],
        }
        _atomic_write_json(report, state)
        for item in state["objects"]:
            source = store.root.joinpath(*PurePosixPath(item["relative_path"]).parts)
            output = target.joinpath(*PurePosixPath(item["relative_path"]).parts)
            output.parent.mkdir(parents=True, exist_ok=True)
            if output.exists():
                raise ArchiveV2Error(f"Quarantine target already exists: {output}")
            actual_before = _digest_file(source)
            temporary = output.with_name(output.name + ".quarantine-tmp")
            with source.open("rb") as original, temporary.open("xb") as copied:
                shutil.copyfileobj(original, copied, 1024 * 1024)
                copied.flush()
                os.fsync(copied.fileno())
            if _digest_file(temporary) != actual_before:
                temporary.unlink(missing_ok=True)
                raise ArchiveV2Error(f"Quarantine copy changed: {source}")
            os.replace(temporary, output)
            source.unlink()
            item["status"] = "quarantined"
            item["quarantine_path"] = output.as_posix()
            _atomic_write_json(report, state)
        if (store.root / "objects").exists():
            for directory in sorted(
                (path for path in (store.root / "objects").rglob("*") if path.is_dir()),
                key=lambda path: len(path.parts),
                reverse=True,
            ):
                try:
                    directory.rmdir()
                except OSError:
                    pass
    return state
