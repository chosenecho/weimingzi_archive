"""Render complete batches from a global package.plan without replanning."""

from contextlib import nullcontext
import gzip
import hashlib
import os
from pathlib import Path

import package


_MAX_BYTES = 37 * 1024**3 // 4
_MAX_COUNT = 6


def batches(plan):
    """Keep each phase in plan order and close all overlapping file spans."""
    result = []
    media = ("video", "audio")
    for phase in ("other", *media):
        volumes = [v for v in plan if (v["group"] if v["group"] in media else "other") == phase]
        last = {e["key"]: i for i, v in enumerate(volumes) for e in v["entries"]}
        batch = []
        used = start = end = 0
        for i, volume in enumerate(volumes):
            for entry in volume["entries"]:
                end = max(end, last[entry["key"]])
            if i < end:
                continue
            group = volumes[start:i + 1]
            start = i + 1
            size = sum(v["size_bound"] for v in group)
            if len(group) > _MAX_COUNT or size > _MAX_BYTES:
                raise ValueError(f"indivisible group exceeds batch budget: {group[0]['name']}")
            if len(batch) + len(group) > _MAX_COUNT or used + size > _MAX_BYTES:
                result.append(batch)
                batch, used = [], 0
            batch.extend(group)
            used += size
        if batch:
            result.append(batch)
    return result


class _Discard:
    def write(self, data):
        return len(data)


class _Reader:
    """Hash the stored bytes during the same pass that checks TAR contents."""

    def __init__(self, source):
        self.source = source
        self.digest = hashlib.sha256()

    def read(self, size):
        data = self.source.read(size)
        self.digest.update(data)
        return data


def _expect(stream, expected, name):
    if stream.read(len(expected)) != expected:
        raise ValueError(f"invalid TAR header or padding: {name}")


def _verify(path, volume, record, files, parts, pending):
    with path.open("rb") as source:
        raw = _Reader(source)
        context = (gzip.GzipFile(fileobj=raw, mode="rb")
                   if path.name.endswith(".gz") else nullcontext(raw))
        with context as stream:
            used = 0
            for entry in volume["entries"]:
                key = entry["key"]
                header = package._header(entry)
                _expect(stream, header, key)
                used += len(header)
                if entry.get("offset", used) != used:
                    raise ValueError(f"wrong member offset: {key}")
                whole = pending.setdefault(key, hashlib.sha256())
                length = remaining = entry["length"]
                digest = whole if length == files[key]["size"] else hashlib.sha256()
                while remaining:
                    block = stream.read(min(remaining, 1024**2))
                    if not block:
                        raise ValueError(f"truncated member: {key}")
                    digest.update(block)
                    if digest is not whole:
                        whole.update(block)
                    remaining -= len(block)
                if digest.hexdigest() != next(parts[key])["sha256"]:
                    raise ValueError(f"member SHA-256 mismatch: {key}")
                if entry["position"] + length == files[key]["size"]:
                    if pending.pop(key).hexdigest() != files[key]["sha256"]:
                        raise ValueError(f"file SHA-256 mismatch: {key}")
                padding = package._padding(length)
                _expect(stream, bytes(padding), key)
                used += length + padding
            _expect(stream, bytes(volume["tar_size"] - used), path.name)
            if stream.read(1):
                raise ValueError(f"trailing TAR data: {path.name}")
        if source.tell() != record["size"] or raw.digest.hexdigest() != record["sha256"]:
            raise ValueError(f"volume size or SHA-256 mismatch: {path.name}")


def render(batch, tag, files, sources, dest=None, *, discover=False):
    """Return pack-compatible parts and volumes for this batch only.

    Without dest, count and hash only. The caller owns all files on failure.
    """
    needed = sum(v["size_bound"] for v in batch)
    if len(batch) > _MAX_COUNT or needed > _MAX_BYTES:
        raise ValueError("batch exceeds budget")
    if dest is not None:
        dest = Path(dest)
        if any(dest.iterdir()):
            raise FileExistsError("volume destination must be empty")
        package._check_space(dest, needed)

    positions = {}
    for volume in batch:
        name = volume["name"]
        if not name or Path(name).name != name or name in (".", "..") or ":" in name:
            raise ValueError(f"unsafe volume name: {name}")
        for entry in volume["entries"]:
            key = entry["key"]
            if entry["position"] != positions.get(key, 0):
                raise ValueError(f"non-contiguous parts: {key}")
            positions[key] = entry["position"] + entry["length"]

    states = {}
    for key, size in positions.items():
        st = sources[key].lstat()
        if size != files[key]["size"] or st.st_size != size:
            raise ValueError(f"incomplete batch or wrong source size: {key}")
        states[key] = package._state(st)

    parts = {key: [] for key in positions}
    records = []
    pending = {}
    for volume in batch:
        name = volume["name"]
        output = nullcontext(_Discard())
        if dest is not None:
            package._check_space(dest, needed)
            output = (dest / name).open("xb")
        with output as out:
            writer = package._VolumeWriter(out, volume["size_bound"])
            context = (gzip.GzipFile(filename="", mode="wb", fileobj=writer,
                                     mtime=0, compresslevel=6)
                       if name.endswith(".gz") else nullcontext(writer))
            with context as stream:
                package._write_tar(stream, volume, tag, files, sources, states, pending, parts, discover)
            if dest is not None:
                out.flush()
                os.fsync(out.fileno())
            records.append(dict(release=tag, name=name, size=writer.size,
                                sha256=writer.digest.hexdigest()))
        needed -= volume["size_bound"]
    if pending:
        raise ValueError("unfinished source files")

    if dest is not None:
        readers = {key: iter(rows) for key, rows in parts.items()}
        verified = {}
        for volume, record in zip(batch, records):
            _verify(dest / record["name"], volume, record, files, readers, verified)
        if verified:
            raise ValueError("unfinished readback files")
    return parts, records
