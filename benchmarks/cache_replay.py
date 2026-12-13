"""Exercise a local cache across interpreter changes using synthetic inputs."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import compare


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("other_python", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="wmcache_") as td:
        root = Path(td)
        ids = ["BV1", "BV12", "BV123"]
        compare.seed(root / "source", ids, [], 3)
        source = root / "source/archive"
        with closing(sqlite3.connect(source / "state/biliyt.db")) as db, db:
            db.execute("UPDATE videos SET aid=video_id")
        repo = root / "repo"
        compare.initialize(repo, root / "source", ids)
        shutil.copytree(compare.ROOT / "scripts", repo / "scripts", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        cache = repo / ".state/comment-digests.json"

        def run(python, expected_hits, changed=None):
            with tempfile.TemporaryDirectory(dir=root) as out:
                command = [str(python), "scripts/package_delta.py", "--modules", "archive",
                           "--biliyt-root", str(source), "--dist-root", out]
                if expected_hits is not None:
                    command.append("--comment-cache")
                log = subprocess.check_output(command, cwd=repo, encoding="utf8",
                                               env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
                if expected_hits is not None and f"Comment cache hits: {expected_hits}\n" not in log:
                    raise AssertionError(log)
                if not changed:
                    if "No changed" not in log or list(Path(out).glob("*/MANIFEST.json")):
                        raise AssertionError(log)
                    return
                records = [json.loads(line) for path in Path(out).glob("*/CHANGES.jsonl")
                           for line in path.read_bytes().splitlines()]
                if [r["entity_key"] for r in records] != [f"{compare.GROUP}:{changed}"]:
                    raise AssertionError(records)
                return compare.artifacts(Path(out))

        for python in (sys.executable, args.other_python, sys.executable):
            run(python, 0)
            run(python, len(ids))
        # A file-only edit leaves the database proof intact, but the new video
        # package must still contain the carrier's SQL comments and FTS rows.
        path = next((source / "downloads/bilibili" / compare.GROUP).glob("*1].info.json"))
        original = path.read_bytes()
        path.write_bytes(b'{"description":"file-only edit"}')
        compare.compare(run(sys.executable, None, "video:BV1"), run(sys.executable, len(ids), "video:BV1"))
        path.write_bytes(original)
        cache.unlink()
        run(sys.executable, 0)
        run(sys.executable, len(ids))
        with closing(sqlite3.connect(source / "state/biliyt.db")) as db, db:
            db.execute("UPDATE comments SET content='updated' WHERE oid='BV1' AND rpid='0'")
        reference = run(sys.executable, None, "comments:video:BV1")
        compare.compare(reference, run(sys.executable, len(ids) - 1, "comments:video:BV1"))
        cache.write_bytes(b"interrupted")
        compare.compare(reference, run(sys.executable, 0, "comments:video:BV1"))
        print("Interpreter transitions, file-only video package, deletion, edited carrier and interrupted cache verified.")


if __name__ == "__main__":
    main()
