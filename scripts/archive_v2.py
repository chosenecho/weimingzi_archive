#!/usr/bin/env python3
"""Command line entry point for the archive format 2 private store."""

from __future__ import annotations

import argparse
from pathlib import Path
import json
import sqlite3
import sys

from archive_v2 import ArchiveStore, ArchiveV2Error
from archive_v2.release import (
    apply_release,
    compare_stores,
    pack_base_release,
    publish_public_delta,
    record_base_release,
    restore_release_chain,
    scan_public_store,
)
from archive_v2.snapshot import (
    build_public_store,
    create_snapshot,
    restore_snapshot,
    update_public_store,
    verify_snapshot,
)
from archive_v2.store import quarantine_unreferenced_objects, utc_now


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _read_json_file(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ArchiveV2Error(f"Expected a JSON object: {path}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create an empty private archive store")
    init.add_argument("store")
    init.add_argument("--preserve-directory", action="store_true")

    ingest = commands.add_parser("ingest", help="import a stable target tree")
    ingest.add_argument("store")
    ingest.add_argument("--source", required=True)
    ingest.add_argument("--platform", required=True)
    ingest.add_argument("--target", required=True)
    ingest.add_argument("--target-uid")
    ingest.add_argument("--delivery-key", required=True)
    ingest.add_argument("--sequence", type=int)
    ingest.add_argument("--observed-at")
    ingest.add_argument("--source-kind", default="upstream-snapshot")
    ingest.add_argument("--label", default="")
    ingest.add_argument("--metadata")
    ingest.add_argument(
        "--omit-role",
        action="append",
        default=[],
        help="recognize but omit a file role without reading its bytes",
    )

    contract = commands.add_parser("check-contract", help="compare upstream contract to pinned digest")
    contract.add_argument("--upstream", required=True, type=Path)
    contract.add_argument("--online", action="store_true", help="also check upstream main")
    upgrade = commands.add_parser("upgrade-contract", help="upgrade derived records and FTS once")
    upgrade.add_argument("store")
    stats = commands.add_parser("stats")
    stats.add_argument("store")

    verify = commands.add_parser("verify", help="verify every stored object")
    verify.add_argument("store")

    rebuild = commands.add_parser("rebuild-search", help="rebuild and validate the FTS5 index")
    rebuild.add_argument("store")
    audit = commands.add_parser("audit", help="read-only archive completeness checks")
    audit.add_argument("store")
    audit.add_argument("--baseline", type=Path, help="previous catalog.sqlite for comparison only")
    audit.add_argument("--baseline-delta", type=Path, action="append", default=[],
                       help="previous delta manifest, repeat for each delta")
    audit.add_argument("--legacy-db", type=Path, help="original biliyt.db")
    audit.add_argument("--catalog", type=Path, help="public catalog directory")
    audit.add_argument("--github", action="store_true", help="verify release digests via gh")
    audit.add_argument("--expected-view", type=Path, help="pinned store_view JSON")
    audit.add_argument("--probe", action="append", help="Chinese literal of at least 3 characters")

    search = commands.add_parser("search")
    search.add_argument("store")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=20)

    metadata = commands.add_parser("metadata", help="read complete video JSON by exact video or part ID")
    metadata.add_argument("store")
    metadata.add_argument("video_id")
    metadata.add_argument("--platform")
    metadata.add_argument("--target")

    reindex = commands.add_parser("reindex-videos", help="refresh video search after upgrading")
    reindex.add_argument("store")

    snapshot = commands.add_parser("snapshot", help="write a complete snapshot")
    snapshot.add_argument("store")
    snapshot.add_argument("destination")
    snapshot.add_argument("--kind", choices=("internal", "public"), default="internal")
    snapshot.add_argument("--created-at")

    verify_snapshot_parser = commands.add_parser("verify-snapshot")
    verify_snapshot_parser.add_argument("snapshot")

    restore = commands.add_parser("restore", help="restore a snapshot directory")
    restore.add_argument("snapshot")
    restore.add_argument("destination")

    public = commands.add_parser("public", help="build a sanitized public projection")
    public.add_argument("store")
    public.add_argument("destination")
    public.add_argument("--observed-at")

    public_update = commands.add_parser(
        "public-update", help="project only changed public files into an existing store"
    )
    public_update.add_argument("private_store")
    public_update.add_argument("public_store")
    public_update.add_argument("--observed-at")
    public_update.add_argument("--delta-directory")

    object_audit = commands.add_parser(
        "audit-objects", help="report files not registered in the catalogue"
    )
    object_audit.add_argument("store")

    quarantine = commands.add_parser(
        "quarantine-objects",
        help="move unreferenced objects into an isolated evidence directory",
    )
    quarantine.add_argument("store")
    quarantine.add_argument("destination")
    quarantine.add_argument("--report", required=True)

    pack_base = commands.add_parser(
        "pack-base", help="pack a new archive-v2 baseline"
    )
    pack_base.add_argument("store")
    pack_base.add_argument("release")
    pack_base.add_argument("--tag", required=True)
    pack_base.add_argument(
        "--kind", choices=("public", "internal"), default="public"
    )
    pack_base.add_argument("--created-at")

    record_base = commands.add_parser(
        "record-base",
        help="mark the publisher store as the source of a packed baseline",
    )
    record_base.add_argument("store")
    record_base.add_argument("release")

    public_delta = commands.add_parser(
        "public-delta",
        help="project and publish one public archive-v2 delta package",
    )
    public_delta.add_argument("private_store")
    public_delta.add_argument("public_store")
    public_delta.add_argument("release")
    public_delta.add_argument("--tag", required=True)
    public_delta.add_argument("--base", required=True)
    public_delta.add_argument("--parent", required=True)
    public_delta.add_argument("--sequence", required=True, type=int)
    public_delta.add_argument("--observed-at")
    public_delta.add_argument("--created-at")

    apply_release_parser = commands.add_parser(
        "apply-release", help="apply one archive-v2 base or delta"
    )
    apply_release_parser.add_argument("store")
    apply_release_parser.add_argument("release")
    apply_release_parser.add_argument("--applied-at")

    restore_chain = commands.add_parser(
        "restore-chain", help="restore an archive-v2 base and deltas in order"
    )
    restore_chain.add_argument("destination")
    restore_chain.add_argument("releases", nargs="+")

    compare = commands.add_parser(
        "compare-stores", help="compare public content views of two stores"
    )
    compare.add_argument("left")
    compare.add_argument("right")

    scan_public = commands.add_parser(
        "scan-public", help="scan packaged public objects for private markers"
    )
    scan_public.add_argument("store")

    view = commands.add_parser("view", help="emit content digests for a future audit")
    view.add_argument("store")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            root = Path(args.store).resolve()
            if args.preserve_directory and root.exists():
                if not root.is_dir() or any(root.iterdir()):
                    raise ArchiveV2Error(
                        "--preserve-directory requires an existing empty directory"
                    )
            store = ArchiveStore.initialize(root)
            _print({"store": str(store.root), "format_version": 2})
        elif args.command == "ingest":
            store = ArchiveStore(args.store)
            metadata = (
                _read_json_file(Path(args.metadata)) if args.metadata else {}
            )
            result = store.ingest_tree(
                args.source,
                platform=args.platform,
                target_id=args.target,
                target_uid=args.target_uid,
                delivery_key=args.delivery_key,
                sequence=(
                    args.sequence if args.sequence is not None else store.next_sequence()
                ),
                observed_at=args.observed_at or utc_now(),
                source_kind=args.source_kind,
                label=args.label,
                metadata=metadata,
                omit_roles=args.omit_role,
            )
            _print(result)
        elif args.command == "check-contract":
            from archive_v2.contract import check_contract
            result = check_contract(args.upstream, online=args.online)
            _print(result)
            return int(bool(result["errors"]))
        elif args.command == "upgrade-contract":
            from archive_v2.contract import VERSION
            _print({"contract": VERSION, "updated": ArchiveStore(args.store).upgrade_search()})
        elif args.command == "stats":
            _print(ArchiveStore(args.store).stats())
        elif args.command == "verify":
            result = ArchiveStore(args.store).verify_objects()
            _print(result)
            return 0 if not result["failures"] else 1
        elif args.command == "view":
            from archive_v2.release import store_view
            _print(store_view(ArchiveStore(args.store)))
        elif args.command == "rebuild-search":
            store = ArchiveStore(args.store)
            _print({"rebuilt": store.upgrade_search(force=True)})
        elif args.command == "audit":
            from archive_v2.audit import DEFAULT_PROBES, audit
            result = audit(
                ArchiveStore(args.store), baseline=args.baseline, deltas=args.baseline_delta,
                legacy_db=args.legacy_db, catalog=args.catalog, github=args.github,
                expected_view=args.expected_view, probes=args.probe or DEFAULT_PROBES,
            )
            _print(result)
            return 0 if result["ok"] else 1
        elif args.command == "search":
            rows = ArchiveStore(args.store).search(args.query, limit=args.limit)
            _print([dict(row) for row in rows])
        elif args.command == "metadata":
            _print(ArchiveStore(args.store).video_metadata(
                args.video_id, platform=args.platform, target_id=args.target,
            ))
        elif args.command == "reindex-videos":
            store = ArchiveStore(args.store)
            with store.exclusive_lock(), store.connection() as db, db:
                keys = db.execute(
                    "SELECT DISTINCT platform,target_id,kind,item_key FROM records WHERE kind='video'"
                ).fetchall()
                store.refresh_search_keys(db, record_keys=[tuple(row) for row in keys])
            _print({"videos": len(keys)})
        elif args.command == "snapshot":
            root = create_snapshot(
                ArchiveStore(args.store),
                args.destination,
                kind=args.kind,
                created_at=args.created_at,
            )
            _print({"snapshot": str(root), "manifest": verify_snapshot(root)})
        elif args.command == "verify-snapshot":
            _print(verify_snapshot(args.snapshot))
        elif args.command == "restore":
            store = restore_snapshot(args.snapshot, args.destination)
            _print({"store": str(store.root), **store.stats()})
        elif args.command == "public":
            store, report = build_public_store(
                ArchiveStore(args.store),
                args.destination,
                observed_at=args.observed_at,
            )
            _print({"store": str(store.root), **report})
        elif args.command == "public-update":
            _print(
                update_public_store(
                    ArchiveStore(args.private_store),
                    ArchiveStore(args.public_store),
                    observed_at=args.observed_at,
                    delta_directory=args.delta_directory,
                )
            )
        elif args.command == "audit-objects":
            _print(ArchiveStore(args.store).object_audit())
        elif args.command == "quarantine-objects":
            _print(
                quarantine_unreferenced_objects(
                    ArchiveStore(args.store), args.destination, args.report
                )
            )
        elif args.command == "pack-base":
            _print(
                pack_base_release(
                    ArchiveStore(args.store),
                    args.release,
                    tag=args.tag,
                    created_at=args.created_at,
                    distribution_kind=args.kind,
                )
            )
        elif args.command == "record-base":
            _print(record_base_release(ArchiveStore(args.store), args.release))
        elif args.command == "public-delta":
            _print(
                publish_public_delta(
                    ArchiveStore(args.private_store),
                    ArchiveStore(args.public_store),
                    args.release,
                    tag=args.tag,
                    base_tag=args.base,
                    parent_tag=args.parent,
                    sequence=args.sequence,
                    observed_at=args.observed_at,
                    created_at=args.created_at,
                )
            )
        elif args.command == "apply-release":
            _print(
                apply_release(
                    args.store, args.release, applied_at=args.applied_at
                )
            )
        elif args.command == "restore-chain":
            store = restore_release_chain(args.destination, args.releases)
            _print({"store": str(store.root), **store.stats()})
        elif args.command == "compare-stores":
            _print(
                compare_stores(
                    ArchiveStore(args.left), ArchiveStore(args.right)
                )
            )
        elif args.command == "scan-public":
            _print(scan_public_store(ArchiveStore(args.store)))
        else:  # pragma: no cover - argparse enforces the command set.
            raise ArchiveV2Error(f"Unknown command: {args.command}")
    except (ArchiveV2Error, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(f"archive-v2: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
