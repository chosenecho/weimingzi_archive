"""Restore the pinned archive database in a disposable directory for incremental comparison."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from archive_schema import PARENTS
from entity_index import content_digest
from semantic import parent_changed


def restore_published(root, repo, cache, destination):
    from restore import (load_release_index, validate_manifest, select_assets,
                         restore_single_release, main_database_path)
    index = load_release_index(root / "catalog/releases.json")
    stream = index["streams"]["archive"]
    for entry in [stream["base"], *stream["deltas"]]:
        tag = entry["tag"]
        directory = root / "manifests" / tag
        raw = (directory / "MANIFEST.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry["manifest_sha256"]:
            raise ValueError(f"Published manifest digest mismatch: {tag}")
        manifest = validate_manifest(json.loads(raw))
        if tag != manifest["tag"]:
            raise ValueError("Unexpected published tag")
        folder = cache / tag
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl"):
            if (directory / name).is_file():
                shutil.copyfile(directory / name, folder / name)
        for asset in select_assets(manifest, "db", None, ["archive"]):
            name = asset["name"]
            path = folder / name
            if not path.is_file():
                with tempfile.TemporaryDirectory(dir=folder) as tmp:
                    subprocess.run(["gh", "release", "download", tag, "--repo", repo,
                                    "--pattern", name, "--dir", tmp], check=True)
                    (Path(tmp) / name).replace(path)
        result = restore_single_release(repo=repo, tag=tag, work_dir=folder, dest_dir=destination,
                                        preset="db", groups=None, modules=["archive"], tiers=None,
                                        online=False, skip_verify=False, list_only=False)
        if result.status != "applied":
            raise ValueError(f"Published database was not restored: {tag}")
    return main_database_path(destination, "archive")


def select_parents(parents, previous, published_db):
    """Never compare an incoming row against a stale or unrelated database."""
    with closing(sqlite3.connect(published_db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        for table, (kind, key, _) in PARENTS.items():
            selected = []
            for item in parents[table]:
                record = item["entity_record"]
                old = previous.get(record["entity_key"])
                if old:
                    row = db.execute(f"SELECT * FROM {table} WHERE target_id=? AND {key}=?",
                                     (item["group"], record["item_id"])).fetchone()
                    if row is None or content_digest(dict(row)) != old["content_sha256"]:
                        raise ValueError(f"Published row digest mismatch: {record['entity_key']}")
                    if not parent_changed(kind, dict(row), item["row"], old, record):
                        continue
                selected.append(item)
            parents[table] = selected
