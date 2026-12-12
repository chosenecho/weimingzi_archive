"""Compare serial and overlapping delta snapshots on one disposable input tree."""
from __future__ import annotations

import argparse
import cProfile
import json
import pstats
import statistics
import sys
import tempfile
import time
from pathlib import Path

import compare

sys.path.insert(0, str(compare.ROOT / "scripts"))
from package_delta import prepare_delta_inputs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--size", type=int, default=1800)
    parser.add_argument("--comments", type=int, default=120)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--profile", action="store_true", help="Also profile the serial preparation pass")
    args = parser.parse_args()
    if min(args.size, args.rounds) < 1 or args.comments < 0:
        parser.error("Expected positive size and rounds, nonnegative comments")
    with tempfile.TemporaryDirectory(prefix="wm_snapshot_") as td:
        root = Path(td)
        source = root / "source"
        ids = [f"BV1{i:09d}" for i in range(args.size)]
        compare.seed(source, ids, ids[:10], args.comments)
        initial = compare.fingerprint(source)
        inputs = source / "asr", source / "archive", {"asr", "archive"}
        times = {"serial": [], "parallel": []}
        expected = None
        for i in range(args.rounds + 1):
            for mode in reversed(times) if i % 2 else times:
                with tempfile.TemporaryDirectory(dir=root) as work:
                    start = time.perf_counter()
                    dbs, folder, meta, buffer = prepare_delta_inputs(*inputs, Path(work) / "inputs",
                                                                     parallel=mode == "parallel")
                    seconds = time.perf_counter() - start
                    if i:
                        times[mode].append(seconds)
                    observed = (meta, {name: compare.digest(p) for name, p in dbs.items()},
                                compare.inventory(folder) if folder.exists() else {},
                                {p.relative_to(folder).as_posix(): data for p, data in buffer.items()})
                    if expected is not None and observed != expected:
                        raise AssertionError(f"Snapshot mismatch at {mode} round {i}")
                    expected = observed
        if initial != compare.fingerprint(source):
            raise AssertionError("Input changed during measurement")
        print(json.dumps(dict(config=vars(args), source=initial, files=meta["file_count"], seconds=times,
                              medians={k: statistics.median(v) for k, v in times.items()})), flush=True)
        if args.profile:
            pr = cProfile.Profile()
            pr.runcall(prepare_delta_inputs, *inputs, root / "profile")
            pstats.Stats(pr).strip_dirs().sort_stats("tottime").print_stats(25)


if __name__ == "__main__":
    main()
