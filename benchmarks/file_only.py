"""Compare Archive CLI runs with unchanged SQL and linked video file edits."""
import argparse
import json
import shutil
import sqlite3
import statistics
import tempfile
from contextlib import closing
from pathlib import Path

import compare


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous_scripts", type=Path, help="trusted prior scripts directory with --comment-cache")
    parser.add_argument("--size", type=int, default=300)
    parser.add_argument("--comments", type=int, default=120)
    parser.add_argument("--changes", type=int, default=10)
    args = parser.parse_args()
    if not 0 < args.changes <= args.size or args.comments < 1:
        parser.error("require at least one comment and 1 <= changes <= size")
    ids = [f"BV1{i:09d}" for i in range(args.size)]
    changed = ids[:args.changes]
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source"
        compare.seed(source, ids, [], args.comments)
        with closing(sqlite3.connect(source / "archive/state/biliyt.db")) as db, db:
            db.execute("UPDATE videos SET aid=video_id")
        compare.initialize(root / "base-repo", source, ids)
        for path in (source / "archive/downloads/bilibili" / compare.GROUP).glob("*.info.json"):
            if any(f"[{vid}]" in path.name for vid in changed):
                path.write_bytes(b'{"description":"changed"}')
        fingerprint = compare.fingerprint(source)
        times = {}
        for name, scripts in (("before", args.previous_scripts), ("after", compare.ROOT / "scripts")):
            shutil.copytree(root / "base-repo", root / name, ignore=shutil.ignore_patterns("scripts"))
            shutil.copytree(scripts, root / name / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
            print(json.dumps({name: {p.name: compare.digest(p) for p in scripts.glob("*.py")}}), flush=True)
            times[name] = []
        reference = None
        # First populate each independent cache, then warm once before collecting five pairs.
        for i in range(7):
            for name in reversed(times) if i % 2 else times:
                with tempfile.TemporaryDirectory(dir=root) as out:
                    hits = []
                    elapsed, results = compare.delta(root / name, source, "archive", Path(out), changed, hits)
                    if hits != [args.size if i else 0]:
                        raise AssertionError((name, i, hits))
                    if reference is None:
                        reference = results
                    else:
                        compare.compare(reference, results)
                    if i >= 2:
                        times[name].append(elapsed)
                    print(json.dumps(dict(round=i, version=name, seconds=elapsed, hits=hits)), flush=True)
        if fingerprint != compare.fingerprint(source):
            raise AssertionError("Source changed during benchmark")
        print(json.dumps(dict(source=fingerprint, medians={k: statistics.median(v) for k, v in times.items()})))


if __name__ == "__main__":
    main()
