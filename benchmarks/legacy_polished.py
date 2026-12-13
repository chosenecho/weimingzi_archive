"""Replay the known dotted-title correction on copies of an existing light restore."""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from compare import ROOT
from archive_common import sha256_file
from restore import merge_delta_sqlite_db, parse_checksums

TAG = "polished-delta-2021.01.22-2024.09.30"
BASE = "polished-base-2017.12.14-2026.11.26"
DB = Path("data/db/polished.db")
DELTA = Path("data/db/deltas") / (TAG + ".db")


def rows(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [{k: row[k] for k in row.keys() if k != "id"} for row in db.execute(
            "SELECT * FROM polished_documents ORDER BY source_group, video_id")]


def check(source, dest):
    state = json.loads((source / ".weimingzi-restore.json").read_bytes())["releases"]
    for tag in (BASE, TAG):
        directory = ROOT / "manifests" / tag
        sums = parse_checksums(directory / "SHA256SUMS.txt")
        if sha256_file(directory / "MANIFEST.json") != state[tag]["manifest_sha256"] or (
                sums["MANIFEST.json"] != state[tag]["manifest_sha256"]):
            raise ValueError(f"Restore pin mismatch for {tag}")
    changes = directory / "CHANGES.jsonl"
    if sha256_file(changes) != sums[changes.name]:
        raise ValueError("Change digest mismatch")
    records = [json.loads(line) for line in changes.read_bytes().splitlines()]
    paths = {r["item_id"]: r["polished_row"]["polished_md_path"] for r in records}
    if (len(set(paths.values())) != 7 or len(records) != 7
            or not {"BV19h411Y7bv_p1", "BV19h411Y7bv_p2"} <= paths.keys()):
        raise ValueError("Incomplete correction set")
    for record in records:
        rel = paths[record["item_id"]]
        if sha256_file(source / rel) != record["files"][rel]:
            raise ValueError(f"Incorrect correction for {record['item_id']}")
    for path in (DB, DELTA):
        (dest / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / path, dest / path)
    before = rows(dest / DB)
    if {r["video_id"]: r["polished_md_path"] for r in rows(dest / DELTA)} != paths:
        raise ValueError("Delta paths differ from manifest")
    for _ in range(2):
        merge_delta_sqlite_db(DELTA.as_posix(), dest, "polished", records)
        if rows(dest / DB) != before:
            raise ValueError("Reapplying correction changed restored rows")
    print(json.dumps(dict(tag=TAG, rows=len(before), files=len(paths), replays=2)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("restore_root", type=Path)
    with tempfile.TemporaryDirectory() as td:
        check(parser.parse_args().restore_root, Path(td))
