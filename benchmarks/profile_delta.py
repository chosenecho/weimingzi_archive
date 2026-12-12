"""Profile the current CLI with the same synthetic inputs as compare.py."""
from __future__ import annotations

import argparse
import json
import pstats
import random
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import compare


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--size", type=int, default=100)
    parser.add_argument("--comments", type=int, default=120)
    parser.add_argument("--changes", type=int, default=10)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--stages", action="store_true", help="Time parallel stages and include detection worker counters")
    mode.add_argument("--resources", action="store_true", help="Measure process counters separately from cProfile")
    args = parser.parse_args()
    ids = [f"BV1{i:09d}" for i in range(args.size)]
    changed = random.Random(23191782).sample(ids, args.changes)
    with tempfile.TemporaryDirectory(prefix="wmprofile_") as folder:
        root = Path(folder)
        compare.seed(root / "A", ids, [], args.comments)
        compare.seed(root / "B", ids, changed, args.comments)
        compare.initialize(root / "old", root / "A", ids)
        repo = root / "candidate"
        shutil.copytree(root / "old", repo, ignore=shutil.ignore_patterns("scripts"))
        shutil.copytree(compare.ROOT / "scripts", repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        run = subprocess.run
        stats = root / "profile"

        def profile(cmd, **kwargs):
            if cmd[1] == "scripts/package_delta.py":
                helper = "stage_probe.py" if args.stages else "resource_probe.py"
                probe = [str(Path(__file__).resolve().with_name(helper))] if args.resources or args.stages else [
                    "-m", "cProfile", "-o"]
                cmd = [cmd[0], *probe, str(stats), *cmd[1:]]
            return run(cmd, **kwargs)

        for case, edits in (("A", []), ("B", changed)):
            reference = None
            if args.stages:
                (repo / ".state/comment-digests.json").unlink(missing_ok=True)
                for phase in ("cold", "warm"):
                    stats = root / f"stats-{case}-{phase}"
                    stats.mkdir()
                    hits = []
                    with patch.object(subprocess, "run", profile):
                        elapsed, result = compare.delta(repo, root / case, "all", root / (phase + case),
                                                        edits, hits, parallel=True)
                    if phase == "warm":
                        compare.compare(reference, result)
                    reference = result
                    stages = sorted((json.loads(p.read_bytes()) for p in stats.glob("*.json")),
                                    key=lambda row: row["start_ns"])
                    cpu = {}
                    for row in stages:
                        cpu[row["pid"]] = max(cpu.get(row["pid"], 0), row["cpu_total"])
                    expected = Counter(["main", "prepare_delta_inputs", "detect_archive_delta",
                                        "detect_asr_delta", "detect_polished_delta"])
                    if phase == "cold" and args.size >= 96:
                        parts = 12 if args.size >= 384 else 3
                        size = (args.size + parts - 1) // parts
                        expected["frozen_threads"] = len(range(size, args.size, size))
                    if edits:
                        expected.update(["package_asr_delta", "package_archive_delta", "package_polished_delta"])
                        expected["smoke_verify_release"] = 3
                    if hits != [args.size if phase == "warm" else 0] or Counter(r["stage"] for r in stages) != expected:
                        raise AssertionError((hits, stages))
                    print(json.dumps(dict(case=case, phase=phase, config=vars(args), elapsed=elapsed,
                                          cpu_seconds=sum(cpu.values()), stages=stages)), flush=True)
                continue
            for version in (("old", "candidate") if args.resources else ("candidate",)):
                with patch.object(subprocess, "run", profile):
                    _, result = compare.delta(root / version, root / case, "all", root / (version + case), edits)
                if reference is not None:
                    compare.compare(reference, result)
                reference = result
                if args.resources:
                    print(json.dumps(dict(case=case, version=version, config=vars(args),
                                          **json.loads(stats.read_bytes()))), flush=True)
                    stats.unlink()
            if args.resources:
                continue
            summary = pstats.Stats(str(stats)).strip_dirs()
            print(json.dumps(dict(case=case, config=vars(args), seconds=summary.total_tt)))
            summary.sort_stats("cumulative").print_stats(30)
            summary.sort_stats("tottime").print_stats(15)


if __name__ == "__main__":
    main()
