"""Anonymous restore through the loopback client's stable download paths."""

import hashlib
import io
import tarfile
import tempfile
import zlib
from collections import defaultdict
from http.client import HTTPException
from pathlib import Path

import loopback
import manifest
import restore
from manifest import require


class TransferError(OSError):
    """Only public snapshot coordinates are safe to expose to CLI readers."""

    def __init__(self, ref, key, received):
        self.ref, self.key, self.received = ref, key, received
        super().__init__(f"{ref} ({key}, {received} bytes)")


def _headers(response, size, content_range=None):
    require(response.status == (206 if content_range else 200)
            and response.getheader("Content-Range") == content_range,
            "Unexpected HTTP status or Content-Range")
    require(response.getheader("Content-Encoding", "identity").lower() == "identity",
            "Unexpected Content-Encoding")
    require(response.getheader("Content-Length") == str(size)
            and response.getheader("Transfer-Encoding") is None, "Unexpected Content-Length")


def _save(response, path, size, reserve=0):
    """Stream exactly one known-size asset without buffering a volume in memory."""
    _headers(response, size)
    with path.open("xb") as out:
        for block in restore._chunks(response, size):
            restore._allow_space(path.parent, len(block), reserve)
            out.write(block)
        require(not response.read(1), "Excess asset bytes")


def snapshot(client, tag, digest) -> manifest.Snapshot:
    """Authenticate the manifest before trusting any table descriptors."""
    manifest.tag_order(tag)
    restore._digest(digest)
    with client.open(loopback.download_path(tag, "manifest.json")) as response:
        data = response.read(32 * 1024**2 + 1)
        require(len(data) <= 32 * 1024**2 and not response.read(1), "Oversized manifest")
        _headers(response, len(data))
    require(hashlib.sha256(data).hexdigest() == digest, "Manifest SHA-256 mismatch")
    doc = manifest.decode(data)
    require(doc["tag"] == tag, "Manifest tag mismatch")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / tag
        folder.mkdir()
        (folder / "manifest.json").write_bytes(data)
        for name in ("files.jsonl.gz", "items.jsonl.gz"):
            ref = doc["tables"][name]
            manifest._check_descriptor(ref)
            require(ref["size"] <= manifest.MAX_VOLUME, "Oversized table")
            with client.open(loopback.download_path(tag, name)) as response:
                _save(response, folder / name, ref["size"])
        # The pinned loader verifies both compressed tables and their full layout.
        return manifest.load(Path(tmp), tag, digest=digest)


def _whole(response, volume, members, stage, remaining, reserve):
    """Keep one temporary volume on the destination disk, outside downloads/."""
    if restore._free(stage) < volume["size"] + remaining + reserve:
        raise OSError("Insufficient free space for whole volume and remaining output")
    with tempfile.TemporaryDirectory(dir=stage) as cache:
        path = Path(cache) / volume["name"]
        _save(response, path, volume["size"], reserve)
        # _read_volume verifies gzip before decoding, but normally only scans raw TAR.
        if path.name.endswith(".tar"):
            with path.open("rb") as stream:
                restore._check_volume(stream, volume)
        restore._read_volume(path, volume, members, reserve)


def _volume(client, volume, members, stage, remaining, reserve):
    path = loopback.download_path(volume["release"], volume["name"])
    if volume["name"].endswith(".gz"):
        with client.open(path) as response:
            _whole(response, volume, members, stage, remaining, reserve)
        return "verified_volumes"

    category = None
    for part, jobs in members.values():
        start, size = part["offset"], part["length"]
        if not size:
            # A zero-byte file has no legal HTTP byte interval.
            restore._copy_part(io.BytesIO(), part, jobs, reserve)
            continue
        with client.open(path, start=start, length=size) as response:
            if response.status == 200:
                # Reuse this response for every selected member, even after earlier
                # 206s. _read_volume writes by position, never appending to a part.
                _whole(response, volume, members, stage, remaining, reserve)
                return "verified_volumes"
            expected = f"bytes {start}-{start + size - 1}/{volume['size']}"
            _headers(response, size, expected)
            restore._copy_part(response, part, jobs, reserve)
            require(not response.read(1), "Excess range bytes")
            remaining -= size * len(jobs)
            category = "range_volumes"
    return category


def fetch(client, snap, keys, output: Path, *, min_free=0, plan=False) -> dict:
    """Restore from an authenticated snapshot. Counts exclude fetching the snapshot.

    required_bytes includes output and one mandatory gzip cache. A server ignoring
    Range may need up to fallback_cache_bytes in place of the gzip cache. Check
    that space when a 200 arrives, before consuming the response.
    """
    restore._number(min_free)
    with tempfile.TemporaryDirectory() as empty:
        report, targets, groups, index = restore._plan(
            Path(empty), snap.files, snap.volumes, keys, output)
    # The offline planner checks a local store. Its absence says nothing about
    # availability at the public download paths.
    del report["missing_volumes"], report["wrong_size_volumes"]
    remaining = report["required_bytes"]
    cache = max((index[r]["size"] for r in groups if r.endswith(".gz")), default=0)
    report.update(output_bytes=remaining, cache_bytes=cache, required_bytes=remaining + cache,
                  fallback_cache_bytes=max((index[r]["size"] for r in groups), default=0),
                  reserve_bytes=min_free, restored_files=0, transfer_bytes=0,
                  verified_volumes=[], range_volumes=[],
                  space_sufficient=not targets or report["free_bytes"] >= remaining + cache + min_free)
    if plan:
        return report
    if report["conflicts"]:
        raise ValueError(f"Conflicting destination: {report['conflicts'][0]}")
    if not targets:
        return report
    if not report["space_sufficient"]:
        raise OSError("Insufficient free space for download")

    before = client.received
    stage = next(iter(targets.values())).stage
    stage.mkdir(parents=True, exist_ok=True)
    restore._stat(stage, directory=True)
    try:
        for target in targets.values():
            if len(target.ready) == len(target.row["parts"]):
                report["restored_files"] += target.complete([])
        for ref, members in groups.items():
            pending = defaultdict(list)
            for _, jobs in members.values():
                for target, position in jobs:
                    pending[target.key].append(position)
            try:
                category = _volume(client, index[ref], members, stage, remaining, min_free)
                if category:
                    report[category].append(ref)
                for key, positions in pending.items():
                    report["restored_files"] += targets[key].complete(positions)
                remaining -= sum(p["length"] * len(jobs) for p, jobs in members.values())
            except (ValueError, EOFError, HTTPException, tarfile.TarError, zlib.error, OSError) as exc:
                received = client.received - before
                if isinstance(exc, OSError):
                    raise TransferError(ref, next(iter(pending)), received) from exc
                raise ValueError(f"{ref} ({next(iter(pending))}, {received} bytes): {exc}") from exc
    finally:
        for target in targets.values():
            if target.temp and len(target.row["parts"]) == 1:
                target.temp.unlink(missing_ok=True)
    report["transfer_bytes"] = client.received - before
    return report
