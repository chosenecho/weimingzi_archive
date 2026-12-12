"""Measure archive database merge only, comparing both complete SQL outputs and trigram hits."""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import compare
from archive_schema import BILIYT_DDL, rebuild_archive_fts


def seed(path, videos, comments, text):
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        for ddl in BILIYT_DDL:
            db.execute(ddl)
        for i in range(videos):
            oid = str(i)
            db.execute("""INSERT INTO videos(target_id,platform,video_id,aid,title,subtitle_text,archived_at,updated_at)
                          VALUES (?,'bilibili',?,?,?,?,1,1)""",
                       (compare.GROUP, "BV" + oid, oid, "逻辑." + text, "old subtitle" if text == "old" else None))
            db.executemany("""INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,content,fetched_at)
                              VALUES (?,'video',?,1,?,?,1)""",
                           ((compare.GROUP, oid, str(j), f"讨论内容{text} {j}") for j in range(comments)))
        rebuild_archive_fts(db, baseline=text == "old")


WORKER = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, "scripts")
import restore
start = time.perf_counter()
message = restore.merge_delta_sqlite_db("data/db/deltas/update.db", Path.cwd(), "archive")
print(json.dumps([time.perf_counter() - start, message]))
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--videos", type=int, default=200)
    parser.add_argument("--comments", type=int, default=120)
    parser.add_argument("--changed", type=int, default=10)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--previous-scripts", help="compare with a trusted prior scripts directory instead of Git")
    args = parser.parse_args()
    if not (0 < args.changed <= args.videos and args.comments > 0 and args.rounds > 0):
        parser.error("Invalid counts")
    with tempfile.TemporaryDirectory(prefix="wmmerge_") as td:
        root = Path(td)
        seed(root / "base.db", args.videos, args.comments, "old")
        seed(root / "delta.db", args.changed, args.comments, "new")
        if args.previous_scripts:
            shutil.copytree(args.previous_scripts, root / "old/scripts", ignore=shutil.ignore_patterns("__pycache__"))
        else:
            compare.checkout(root / "old")
        shutil.copytree(compare.ROOT / "scripts", root / "new/scripts", ignore=shutil.ignore_patterns("__pycache__"))
        times = {"old": [], "new": []}
        print(json.dumps(dict(args=vars(args), python=sys.version, sqlite=sqlite3.sqlite_version,
                              baseline=compare.inventory(root / "old/scripts") if args.previous_scripts else compare.BASE,
                              candidate=compare.inventory(root / "new/scripts"))), flush=True)
        for version in times:
            folder = root / version / "data/db/deltas"
            folder.mkdir(parents=True)
            shutil.copyfile(root / "delta.db", folder / "update.db")
        reference = None
        for repeat in range(args.rounds + 1):
            for version in (list(times) if repeat % 2 == 0 else reversed(times)):
                repo = root / version
                main_db = repo / "data/db/biliyt.db"
                shutil.copyfile(root / "base.db", main_db)
                seconds, message = json.loads(subprocess.check_output([sys.executable, "-c", WORKER], cwd=repo))
                actual = message, compare.database(main_db)
                if reference is None:
                    reference = actual
                if reference != actual or compare.digest(repo / "data/db/deltas/update.db") != compare.digest(root / "delta.db"):
                    raise AssertionError("Merge changed the input or diverged from the original implementation")
                if repeat:
                    times[version].append(seconds)
                print(f"round={repeat} {version} {seconds:.4f}s", file=sys.stderr, flush=True)
        medians = {key: statistics.median(values) for key, values in times.items()}
        print(json.dumps(dict(seconds=times, medians=medians, speedup=medians["old"] / medians["new"])))


if __name__ == "__main__":
    main()
