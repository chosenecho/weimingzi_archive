"""Measure one isolated Python CLI process. Never log SQL text or input data."""
from __future__ import annotations

import hashlib
import json
import os
import runpy
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch


def process_counters():
    if os.name != "nt":
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
        scale = 1 if sys.platform == "darwin" else 1024
        return {"peak_rss_bytes": usage.ru_maxrss * scale,
                "input_blocks": usage.ru_inblock, "output_blocks": usage.ru_oublock}

    import ctypes as ct
    from ctypes import wintypes as wt

    class Memory(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("faults", wt.DWORD), ("peak", ct.c_size_t),
                    ("rest", ct.c_size_t * 7)]

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    psapi = ct.WinDLL("psapi", use_last_error=True)
    kernel.GetCurrentProcess.restype = wt.HANDLE
    process = wt.HANDLE(kernel.GetCurrentProcess())
    transfers = (ct.c_uint64 * 6)()
    mem = Memory(ct.sizeof(Memory))
    if not kernel.GetProcessIoCounters(process, ct.byref(transfers)):
        raise ct.WinError(ct.get_last_error())
    if not psapi.GetProcessMemoryInfo(process, ct.byref(mem), mem.size):
        raise ct.WinError(ct.get_last_error())
    return {"peak_rss_bytes": mem.peak, "read_bytes": transfers[3], "write_bytes": transfers[4]}


def main():
    report = Path(sys.argv[1])
    sys.argv = sys.argv[2:]
    sys.path[0] = str(Path(sys.argv[0]).resolve().parent)
    metrics = Counter(sql_statements=0, sha256_bytes=0)
    connect, sha256 = sqlite3.connect, hashlib.sha256

    def count_sql(statement):
        metrics["sql_statements"] += 1

    def traced_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(count_sql)
        return db

    class Digest:
        def __init__(self, data=b"", **kwargs):
            self.inner = sha256(data, **kwargs)
            metrics["sha256_bytes"] += memoryview(data).nbytes

        def update(self, data):
            self.inner.update(data)
            metrics["sha256_bytes"] += memoryview(data).nbytes

        def __getattr__(self, name):
            return getattr(self.inner, name)

    start = time.process_time()
    with patch.object(sqlite3, "connect", traced_connect), patch.object(hashlib, "sha256", Digest):
        try:
            runpy.run_path(sys.argv[0], run_name="__main__")
        finally:
            metrics["cpu_seconds"] = time.process_time() - start
            metrics.update(process_counters())
            report.write_text(json.dumps(metrics), encoding="utf8")


if __name__ == "__main__":
    main()
