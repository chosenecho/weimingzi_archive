"""Record stage wall times and per-process resource counters for a synthetic CLI run."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sys
import time
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from unittest.mock import patch

from resource_probe import process_counters


def measure(report, fn, *args, **kwargs):
    start = time.time_ns()
    clock = time.perf_counter()
    result = fn(*args, **kwargs)
    row = dict(pid=os.getpid(), stage=fn.__name__, start_ns=start,
               seconds=time.perf_counter() - clock, cpu_total=time.process_time(), **process_counters())
    if fn.__name__ == "smoke_verify_release":
        row["stream"] = args[0].name.split("-", 1)[0]
    (report / f"{start}-{os.getpid()}-{fn.__name__}-{id(args)}.json").write_text(json.dumps(row), encoding="utf8")
    return result


def main():
    report = Path(sys.argv[1])
    sys.argv = sys.argv[2:]
    sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
    import package_delta as delta

    class ProfiledPool(concurrent.futures.ProcessPoolExecutor):
        def submit(self, fn, *args, **kwargs):
            return super().submit(measure, report, fn, *args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(concurrent.futures, "ProcessPoolExecutor", ProfiledPool))
        for name in ("prepare_delta_inputs", "detect_archive_delta", "package_asr_delta",
                     "package_archive_delta", "package_polished_delta", "smoke_verify_release"):
            stack.enter_context(patch.object(delta, name, partial(measure, report, getattr(delta, name))))
        return measure(report, delta.main)


if __name__ == "__main__":
    raise SystemExit(main())
