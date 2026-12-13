"""Verify pinned offline baselines with both readers, never touching a real restore."""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from compare import BASE, ROOT, checkout, compare, run
from archive_common import sha256_file, validate_manifest
from restore import main_database_path, parse_checksums, select_assets


def verify_controls(folder):
    manifest = validate_manifest(json.loads((folder / "MANIFEST.json").read_bytes()))
    if manifest["tag"] != folder.name or manifest.get("release_type") != "base":
        raise ValueError(f"Expected a baseline folder: {folder.name}")
    # Git checkouts may have normalized the line endings of JSON or JSONL files.
    # Always check the downloaded bytes against the recorded release digests.
    sums = parse_checksums(ROOT / "manifests" / folder.name / "SHA256SUMS.txt")
    if parse_checksums(folder / "SHA256SUMS.txt") != sums:
        raise ValueError(f"Release checksums differ for {folder.name}")
    controls = ["MANIFEST.json"]
    if "changes" in manifest:
        controls.append(manifest["changes"]["name"])
    for name in controls:
        if sha256_file(folder / name) != sums[name]:
            raise ValueError(f"Local control mismatch for {folder.name}/{name}")
    return manifest


def inspect(dest, stream, tag):
    state = json.loads((dest / ".weimingzi-restore.json").read_bytes())["releases"]
    if set(state) != {tag}:
        raise ValueError("Unexpected restore state")
    state[tag].pop("applied_at_utc", None)
    path = main_database_path(dest, stream)
    table = {"archive": "videos", "polished": "polished_documents", "asr": "media_items"}[stream]
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        count = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        if not count:
            raise ValueError(f"Empty table: {table}")
    tree = {p.relative_to(dest).as_posix(): sha256_file(p) for p in (dest / "data").rglob("*") if p.is_file()}
    return {"state": state, "tree": tree, "rows": count}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("folders", type=Path, nargs="+", help="Local tag directories with checksums and assets")
    parser.add_argument("--preset", choices=("db", "light", "raw", "media", "full"), default="db")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="wmhistory_") as td:
        root = Path(td)
        checkout(root / "old")
        shutil.copytree(ROOT / "scripts", root / "new/scripts", ignore=shutil.ignore_patterns("__pycache__"))
        for source in args.folders:
            folder = source.resolve()
            manifest = verify_controls(folder)
            stream, = manifest["modules"]
            for asset in select_assets(manifest, args.preset, None, None):
                if sha256_file(folder / asset["name"]) != asset["sha256"]:
                    raise ValueError(f"Digest mismatch for {asset['name']}")
            reference = None
            for version in ("old", "new"):
                with tempfile.TemporaryDirectory(dir=root) as dest:
                    elapsed, _ = run(root / version, "restore", "--src-dir", folder, "--dest", dest,
                                     "--tag", folder.name, "--preset", args.preset)
                    result = inspect(Path(dest), stream, folder.name)
                    if reference is not None:
                        compare(reference, result)
                    reference = result
                    print(json.dumps(dict(tag=folder.name, preset=args.preset, seconds=elapsed,
                                          version=BASE if version == "old" else "candidate",
                                          files=len(result["tree"]), rows=result["rows"])), flush=True)


if __name__ == "__main__":
    main()
