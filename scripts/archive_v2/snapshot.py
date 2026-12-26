"""Portable snapshots and a separately sanitized public projection."""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
from pathlib import Path, PurePosixPath
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .store import (
    ArchiveStore,
    ArchiveV2Error,
    FORMAT_VERSION,
    canonical_json,
    utc_now,
    validate_time,
)


MANIFEST_NAME = "ARCHIVE-V2.json"
PROJECTION_POLICY_VERSION = 3
SENSITIVE_KEY = re.compile(
    r"(cookie|authorization|proxy_authorization|password|passwd|"
    r"access[_-]?token|refresh[_-]?token|api[_-]?key|secret|credential|"
    r"session(?:id)?$|csrf|captcha|http_headers|downloader_options|"
    r"request[_-]?headers|^headers$|local_path|filepath)",
    re.IGNORECASE,
)
WINDOWS_PATH = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Z]:[\\/][^ \t\r\n\"'<>]+")
PRIVATE_UNIX_PATH = re.compile(
    r"(?<![A-Za-z0-9])/(?:home|root|opt|var|tmp|users|workspace)/[^ \t\r\n\"'<>]+",
    re.IGNORECASE,
)
SECRET_VALUE = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9._~+/-]+=*|gh[pousr]_[A-Za-z0-9_]+|"
    r"github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{12,})"
)
PUBLIC_TEXT_ROLES = {
    "video_metadata",
    "comments",
    "comment_markdown",
    "subtitle",
    "danmaku",
    "markdown",
    "json",
    "text",
}
QUERY_SAFE_KEYS = {"v", "p", "list", "index", "t"}
QUERY_SAFE_HOSTS = {
    "www.bilibili.com",
    "bilibili.com",
    "t.bilibili.com",
    "space.bilibili.com",
    "www.youtube.com",
    "youtube.com",
    "youtu.be",
}


def _file_digest(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _backup_database(store: ArchiveStore, destination: Path) -> None:
    with closing(sqlite3.connect(store.database)) as source:
        with closing(sqlite3.connect(destination)) as target:
            source.backup(target)


def _copy_object(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def create_snapshot(
    store: ArchiveStore,
    destination: str | os.PathLike[str],
    *,
    kind: str = "internal",
    created_at: str | None = None,
    reset_release_state: bool = False,
) -> Path:
    """Write a self-contained directory snapshot.

    The catalogue is copied through SQLite's backup interface. Objects are
    immutable, so hard links are safe when the destination is local.
    """

    if kind == "public":
        with store.connection(read_only=True) as db:
            if db.execute("SELECT 1 FROM file_versions WHERE role='private_manifest' "
                          "OR relpath LIKE '.biliyt/%' LIMIT 1").fetchone():
                raise ArchiveV2Error("Private collection manifests cannot enter public snapshots")
    target = Path(destination).resolve()
    if target.exists():
        if not target.is_dir() or any(target.iterdir()):
            raise ArchiveV2Error(f"Snapshot destination is not empty: {target}")
        target.rmdir()
    target.mkdir(parents=True)
    _backup_database(store, target / "catalog.sqlite")
    object_root = target / "objects"
    object_root.mkdir()
    with store.connection() as connection:
        rows = list(connection.execute("SELECT sha256 FROM blobs ORDER BY sha256"))
    for row in rows:
        digest = row["sha256"]
        _copy_object(store.blob_path(digest), object_root / digest[:2] / digest)
    if reset_release_state:
        # Validate the distribution copy before pinning its checksum. Never
        # rewrite the publisher's catalogue while preparing a baseline.
        copy = ArchiveStore(target)
        with copy.connection() as db:
            if not copy._upgrade_search(db):
                db.execute("INSERT INTO search_fts(search_fts) VALUES('integrity-check')")
    if kind == "public" or reset_release_state:
        # The publishing store keeps the private-to-public hash relation for
        # later projection updates. Distribution snapshots do not expose it.
        with closing(sqlite3.connect(target / "catalog.sqlite")) as connection:
            if kind == "public":
                connection.execute("DELETE FROM projection_state")
            if reset_release_state:
                connection.execute("DELETE FROM applied_releases")
            connection.commit()
            connection.execute("VACUUM")
    stamp = validate_time(created_at) if created_at else utc_now()
    manifest = {
        "format": "weimingzi-archive-v2",
        "format_version": FORMAT_VERSION,
        "kind": kind,
        "created_at": stamp,
        "catalog_sha256": _file_digest(target / "catalog.sqlite"),
        "objects": len(rows),
    }
    (target / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return target


def verify_snapshot(snapshot: str | os.PathLike[str]) -> dict[str, Any]:
    root = Path(snapshot).resolve()
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ArchiveV2Error(f"Missing snapshot manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("format") != "weimingzi-archive-v2"
        or manifest.get("format_version") != FORMAT_VERSION
    ):
        raise ArchiveV2Error("Unsupported archive snapshot format")
    catalog = root / "catalog.sqlite"
    if not catalog.is_file() or _file_digest(catalog) != manifest.get("catalog_sha256"):
        raise ArchiveV2Error("Snapshot catalogue digest does not match")
    store = ArchiveStore(root)
    result = store.verify_objects()
    if result["failures"]:
        raise ArchiveV2Error(
            "Snapshot object verification failed: "
            + ", ".join(result["failures"][:5])
        )
    if result["checked"] != manifest.get("objects"):
        raise ArchiveV2Error("Snapshot object count does not match its manifest")
    return manifest


def restore_snapshot(
    snapshot: str | os.PathLike[str], destination: str | os.PathLike[str]
) -> ArchiveStore:
    source = Path(snapshot).resolve()
    target = Path(destination).resolve()
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ArchiveV2Error(f"Restore destination is not empty: {target}")
    verify_snapshot(source)
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / "catalog.sqlite", target / "catalog.sqlite")
    (target / "objects").mkdir()
    for path in sorted((source / "objects").glob("*/*")):
        if path.is_file():
            _copy_object(path, target / "objects" / path.parent.name / path.name)
    restored = ArchiveStore(target)
    result = restored.verify_objects()
    if result["failures"]:
        raise ArchiveV2Error("Restored objects failed verification")
    restored.upgrade_search()
    return restored


def _safe_members(archive: tarfile.TarFile) -> list[tarfile.TarInfo]:
    members = archive.getmembers()
    for member in members:
        path = PurePosixPath(member.name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or not (member.isdir() or member.isfile())
        ):
            raise ArchiveV2Error(f"Unsafe archive member: {member.name}")
    return members


def bundle_snapshot(snapshot: str | os.PathLike[str], destination: Path) -> Path:
    root = Path(snapshot).resolve()
    verify_snapshot(root)
    destination = Path(destination).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise ArchiveV2Error(f"Bundle already exists: {destination}")
    with tarfile.open(destination, "x:gz") as archive:
        for path in sorted(root.rglob("*")):
            archive.add(
                path,
                arcname=path.relative_to(root).as_posix(),
                recursive=False,
            )
    return destination


def unbundle_snapshot(bundle: str | os.PathLike[str], destination: Path) -> Path:
    target = Path(destination).resolve()
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ArchiveV2Error(f"Unbundle destination is not empty: {target}")
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(bundle, "r:gz") as archive:
        for member in _safe_members(archive):
            extracted = archive.extractfile(member) if member.isfile() else None
            output = target.joinpath(*PurePosixPath(member.name).parts)
            if member.isdir():
                output.mkdir(parents=True, exist_ok=True)
                continue
            output.parent.mkdir(parents=True, exist_ok=True)
            if extracted is None:
                raise ArchiveV2Error(f"Unreadable archive member: {member.name}")
            with extracted, output.open("xb") as stream:
                shutil.copyfileobj(extracted, stream, 1024 * 1024)
    verify_snapshot(target)
    return target


def _private_host(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(
        (".local", ".internal")
    ):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def _clean_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return value
    if _private_host(parsed.hostname):
        return ""
    query = ""
    if parsed.hostname.lower() in QUERY_SAFE_HOSTS:
        pairs = []
        for part in parsed.query.split("&"):
            key = part.partition("=")[0]
            if key in QUERY_SAFE_KEYS:
                pairs.append(part)
        query = "&".join(pairs)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))


def sanitize_text(value: str) -> str:
    text = SECRET_VALUE.sub("[redacted]", value)
    text = WINDOWS_PATH.sub("[private-path]", text)
    text = PRIVATE_UNIX_PATH.sub("[private-path]", text)
    # URL patterns stop at whitespace and common Markdown/JSON delimiters.
    def replace_url(match: re.Match[str]) -> str:
        candidate = match.group(0).rstrip(".,);]}'\"")
        suffix = match.group(0)[len(candidate) :]
        return _clean_url(candidate) + suffix

    text = re.sub(r"https?://[^\s<>\"']+", replace_url, text)
    return text


def sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): sanitize_value(child)
            for key, child in value.items()
            if not SENSITIVE_KEY.search(str(key))
        }
    if isinstance(value, list):
        return [sanitize_value(child) for child in value]
    if isinstance(value, str):
        stripped = value.strip()
        if (
            len(stripped) >= 2
            and stripped[0] in "[{"
            and stripped[-1] in "]}"
        ):
            try:
                nested = json.loads(stripped)
            except json.JSONDecodeError:
                pass
            else:
                return json.dumps(
                    sanitize_value(nested),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
        return sanitize_text(value)
    return value


def _sanitized_bytes(role: str, file_format: str, raw: bytes, relpath="") -> bytes | None:
    if role not in PUBLIC_TEXT_ROLES:
        return None
    if role in {"video_metadata", "comments", "json"}:
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if isinstance(value, dict):
            if role == "video_metadata":
                value.pop("location", None)
            if relpath == "profile/profile.json" or relpath.startswith("profile/snapshots/"):
                for group, fields in (
                    ("user_info", "sex birthday official vip live_room school profession tags "
                     "fans_medal pendant nameplate sys_notice"),
                    ("relation_stat", "whisper black"), ("upstat", "article"),
                ):
                    if isinstance(value.get(group), dict):
                        for field in fields.split():
                            value[group].pop(field, None)
        return (
            json.dumps(sanitize_value(value), ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
    if role == "danmaku":
        # Danmaku is text inside XML. Keep XML syntax intact by checking the
        # decoded projection before making it public.
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
        return sanitize_text(text).encode("utf-8")
    if file_format in {
        "md",
        "txt",
        "html",
        "htm",
        "srt",
        "vtt",
        "ass",
        "ssa",
        "lrc",
        "ttml",
        "srv1",
        "srv2",
        "srv3",
        "json3",
    }:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
        return sanitize_text(text).encode("utf-8")
    return None


def build_public_store(
    store: ArchiveStore,
    destination: str | os.PathLike[str],
    *,
    observed_at: str | None = None,
) -> tuple[ArchiveStore, dict[str, Any]]:
    """Project current public content into a fresh store.

    Unknown, invalid and media files remain in the private store. They are
    omitted from this projection and counted by role/reason.
    """

    public_store = ArchiveStore.initialize(destination)
    staging = Path(tempfile.mkdtemp(prefix="archive-v2-public-"))
    stamp = validate_time(observed_at) if observed_at else utc_now()
    with store.connection() as connection:
        targets = list(
            connection.execute(
                "SELECT * FROM targets ORDER BY platform,target_id"
            )
        )
    omitted: dict[str, int] = {}
    accepted = 0
    try:
        sequence = 0
        for target in targets:
            platform = target["platform"]
            target_id = target["target_id"]
            root = staging / platform / target_id
            root.mkdir(parents=True, exist_ok=True)
            seen_casefold: dict[str, str] = {}
            projection: list[tuple[str, str, str, str, str, str, int]] = []
            for version in store.current_file_versions(
                platform=platform, target_id=target_id
            ):
                raw = store.blob_path(version["sha256"]).read_bytes()
                if version["role"] in {"image", "inline_image", "profile_image"}:
                    if not version["format"]:
                        omitted["image-without-format"] = (
                            omitted.get("image-without-format", 0) + 1
                        )
                        projection.append(
                            (
                                platform,
                                target_id,
                                version["relpath"],
                                version["sha256"],
                                "",
                                "omitted",
                                PROJECTION_POLICY_VERSION,
                            )
                        )
                        continue
                    projected = raw
                else:
                    projected = _sanitized_bytes(
                        version["role"], version["format"], raw, version["relpath"]
                    )
                if projected is None:
                    reason = (
                        "unsupported-public-format"
                        if version["role"] in PUBLIC_TEXT_ROLES
                        else version["role"]
                    )
                    omitted[reason] = omitted.get(reason, 0) + 1
                    projection.append(
                        (
                            platform,
                            target_id,
                            version["relpath"],
                            version["sha256"],
                            "",
                            "omitted",
                            PROJECTION_POLICY_VERSION,
                        )
                    )
                    continue
                relpath = version["relpath"]
                folded = relpath.casefold()
                if folded in seen_casefold and seen_casefold[folded] != relpath:
                    raise ArchiveV2Error(
                        "Public projection has paths that collide on case-insensitive "
                        f"filesystems: {seen_casefold[folded]} and {relpath}"
                    )
                seen_casefold[folded] = relpath
                output = root.joinpath(*PurePosixPath(relpath).parts)
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(projected)
                projection.append(
                    (
                        platform,
                        target_id,
                        relpath,
                        version["sha256"],
                        sha256(projected).hexdigest(),
                        "current",
                        PROJECTION_POLICY_VERSION,
                    )
                )
                accepted += 1
            public_store.ingest_tree(
                root,
                platform=platform,
                target_id=target_id,
                target_uid=target["platform_uid"],
                delivery_key=f"public-base:{platform}:{target_id}",
                sequence=sequence,
                observed_at=stamp,
                source_kind="public-projection",
                label=f"Public projection of {platform}/{target_id}",
                metadata={"projection": "archive-v2"},
                update_search=False,
            )
            with public_store.connection() as connection:
                connection.executemany(
                    """
                    INSERT INTO projection_state(
                        platform,target_id,relpath,private_sha256,
                        public_sha256,status,policy_version
                    ) VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(platform,target_id,relpath) DO UPDATE SET
                        private_sha256=excluded.private_sha256,
                        public_sha256=excluded.public_sha256,
                        status=excluded.status,
                        policy_version=excluded.policy_version
                    """,
                    projection,
                )
                connection.commit()
            sequence += 1
    finally:
        shutil.rmtree(staging)
    _copy_legacy_projection(store, public_store)
    return public_store, {"accepted": accepted, "omitted": omitted}


def update_public_store(
    private_store: ArchiveStore,
    public_store: ArchiveStore,
    *,
    observed_at: str | None = None,
    delta_directory: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Project only files whose public bytes changed since the last delivery.

    ``delta_directory`` receives the same changed public files in target-tree
    form. Packaging that directory as a delta lets a restore update the public
    store without transferring its complete database again.
    """

    stamp = validate_time(observed_at) if observed_at else utc_now()
    delta_root = Path(delta_directory).resolve() if delta_directory else None
    if delta_root and delta_root.exists() and any(delta_root.iterdir()):
        raise ArchiveV2Error(
            f"Public delta destination is not empty: {delta_root}"
        )
    if delta_root:
        delta_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="archive-v2-update-"))
    changes: list[dict[str, str]] = []
    deliveries: list[dict[str, Any]] = []
    mapping_rows: list[tuple[str, str, str, str, str, str, int]] = []
    unchanged_mappings = 0
    next_sequence = public_store.next_sequence()
    try:
        with private_store.connection() as private_connection:
            targets = list(
                private_connection.execute(
                    "SELECT * FROM targets ORDER BY platform,target_id"
                )
            )
        for target in targets:
            platform = target["platform"]
            target_id = target["target_id"]
            with public_store.connection() as public_connection:
                state = {
                    row["relpath"]: row
                    for row in public_connection.execute(
                        """
                        SELECT * FROM projection_state
                        WHERE platform=? AND target_id=?
                        """,
                        (platform, target_id),
                    )
                }
                public_current = {
                    version["relpath"]: version
                    for version in public_store.current_file_versions(
                        platform=platform, target_id=target_id
                    )
                }
            mappings: list[tuple[str, str, str, str, str, str, int]] = []
            target_changes: list[tuple[str, bytes, str, str]] = []
            seen_casefold: dict[str, str] = {}
            for version in private_store.current_file_versions(
                platform=platform, target_id=target_id
            ):
                prior = state.get(version["relpath"])
                current_public = public_current.get(version["relpath"])
                prior_matches_base = (
                    prior is not None
                    and prior["private_sha256"] == version["sha256"]
                    and prior["policy_version"] == PROJECTION_POLICY_VERSION
                    and (
                        (
                            prior["status"] == "omitted"
                            and current_public is None
                        )
                        or (
                            prior["status"] == "current"
                            and current_public is not None
                            and current_public["sha256"] == prior["public_sha256"]
                        )
                    )
                )
                if prior_matches_base:
                    unchanged_mappings += 1
                    continue
                raw = private_store.blob_path(version["sha256"]).read_bytes()
                if version["role"] in {"image", "inline_image", "profile_image"}:
                    projected = (
                        raw if version["format"] else None
                    )
                else:
                    projected = _sanitized_bytes(
                        version["role"], version["format"], raw, version["relpath"]
                    )
                if projected is None:
                    mappings.append(
                        (
                            platform,
                            target_id,
                            version["relpath"],
                            version["sha256"],
                            "",
                            "omitted",
                            PROJECTION_POLICY_VERSION,
                        )
                    )
                    continue
                public_digest = sha256(projected).hexdigest()
                mappings.append(
                    (
                        platform,
                        target_id,
                        version["relpath"],
                        version["sha256"],
                        public_digest,
                        "current",
                        PROJECTION_POLICY_VERSION,
                    )
                )
                if current_public and current_public["sha256"] == public_digest:
                    continue
                relpath = version["relpath"]
                folded = relpath.casefold()
                if folded in seen_casefold and seen_casefold[folded] != relpath:
                    raise ArchiveV2Error(
                        "Public update has case-colliding paths: "
                        f"{seen_casefold[folded]} and {relpath}"
                    )
                seen_casefold[folded] = relpath
                target_changes.append(
                    (relpath, projected, version["sha256"], public_digest)
                )
            if target_changes:
                root = staging / platform / target_id
                for relpath, projected, _, _ in target_changes:
                    output = root.joinpath(*PurePosixPath(relpath).parts)
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(projected)
                    if delta_root:
                        delta_output = delta_root / platform / target_id / Path(
                            *PurePosixPath(relpath).parts
                        )
                        delta_output.parent.mkdir(parents=True, exist_ok=True)
                        delta_output.write_bytes(projected)
                result = public_store.ingest_tree(
                    root,
                    platform=platform,
                    target_id=target_id,
                    target_uid=target["platform_uid"],
                    delivery_key=(
                        f"public-update:{next_sequence}:{platform}:{target_id}"
                    ),
                    sequence=next_sequence,
                    observed_at=stamp,
                    source_kind="public-projection",
                    label=f"Public projection update for {platform}/{target_id}",
                    metadata={"projection": "archive-v2"},
                )
                public_files = [
                    {
                        "relpath": relpath,
                        "size": len(projected),
                        "sha256": public_digest,
                    }
                    for relpath, projected, _private_digest, public_digest
                    in target_changes
                ]
                deliveries.append(
                    {
                        "platform": platform,
                        "target_id": target_id,
                        "target_uid": target["platform_uid"],
                        "delivery_key": result["delivery_key"],
                        "sequence": next_sequence,
                        "files": public_files,
                    }
                )
                next_sequence += 1
                for relpath, _, private_digest, public_digest in target_changes:
                    changes.append(
                        {
                            "platform": platform,
                            "target_id": target_id,
                            "relpath": relpath,
                            "private_sha256": private_digest,
                            "public_sha256": public_digest,
                            "delivery_id": str(result["delivery_id"]),
                        }
                    )
            if mappings:
                mapping_rows.extend(mappings)
                with public_store.connection() as connection:
                    connection.executemany(
                        """
                        INSERT INTO projection_state(
                            platform,target_id,relpath,private_sha256,
                            public_sha256,status,policy_version
                        ) VALUES(?,?,?,?,?,?,?)
                        ON CONFLICT(platform,target_id,relpath) DO UPDATE SET
                            private_sha256=excluded.private_sha256,
                            public_sha256=excluded.public_sha256,
                            status=excluded.status,
                            policy_version=excluded.policy_version
                        """,
                        mappings,
                    )
                    connection.commit()
    finally:
        shutil.rmtree(staging)
    return {
        "observed_at": stamp,
        "changed": changes,
        "changed_count": len(changes),
        "deliveries": deliveries,
        "projection_updates": [
            {
                "platform": row[0],
                "target_id": row[1],
                "relpath": row[2],
                "private_sha256": row[3],
                "public_sha256": row[4],
                "status": row[5],
                "policy_version": row[6],
            }
            for row in mapping_rows
        ],
        "unchanged_mappings": unchanged_mappings,
        "delta_directory": str(delta_root) if delta_root else None,
    }


def _copy_legacy_projection(
    private_store: ArchiveStore, public_store: ArchiveStore
) -> None:
    with private_store.connection() as source, public_store.connection() as target:
        sources = list(source.execute("SELECT * FROM legacy_sources ORDER BY id"))
        source_map: dict[int, int] = {}
        for item in sources:
            metadata = json.loads(item["metadata_json"] or "{}")
            public_key = "public:" + item["source_key"]
            existing = target.execute(
                "SELECT id FROM legacy_sources WHERE source_key=?", (public_key,)
            ).fetchone()
            if existing:
                public_id = existing["id"]
            else:
                public_id = target.execute(
                    """
                    INSERT INTO legacy_sources(
                        source_key,label,source_sha256,observed_at,
                        schema_version,metadata_json
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (
                        public_key,
                        sanitize_text(item["label"]),
                        item["source_sha256"],
                        item["observed_at"],
                        item["schema_version"],
                        canonical_json(sanitize_value(metadata)),
                    ),
                ).lastrowid
            source_map[item["id"]] = public_id
        rows = list(source.execute("SELECT * FROM legacy_observations ORDER BY id"))
        for item in rows:
            try:
                payload = json.loads(item["payload_json"])
            except json.JSONDecodeError:
                payload = item["payload_json"]
            public_body = sanitize_text(item["body"])
            target.execute(
                """
                INSERT OR IGNORE INTO legacy_observations(
                    source_id,platform,target_id,kind,item_key,title,body,
                    source_url,published_at,payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    source_map[item["source_id"]],
                    item["platform"],
                    item["target_id"],
                    item["kind"],
                    item["item_key"],
                    sanitize_text(item["title"]),
                    public_body,
                    sanitize_text(item["source_url"]),
                    item["published_at"],
                    canonical_json(sanitize_value(payload)),
                ),
            )
        public_store.rebuild_search(target)
        target.commit()
