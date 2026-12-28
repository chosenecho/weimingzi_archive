"""Deterministic local PAX volumes for admitted public bytes.

limits are payload targets in bytes, even for gzip. The independent asset
ceiling includes PAX headers, padding, end records and the gzip envelope.
Complete files use downloads/<key>. Join parts/<key hash>-NNNN in position
order. Only uncompressed TAR has directly addressable data offsets.
"""

from contextlib import nullcontext
import errno
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tarfile


_MIB = 1024 * 1024
MAX_VOLUME_BYTES = 1900 * _MIB
# Reserve slots for manifest, files, items, changes, FORMAT and SHA256SUMS.
MAX_VOLUMES = 900 - 6
DEFAULT_LIMITS = {
    "video": 1536 * _MIB, "audio": 512 * _MIB, "image": 256 * _MIB,
    "metadata": 64 * _MIB, "text": 64 * _MIB, "subtitle": 64 * _MIB,
    "danmaku": 128 * _MIB, "comment": 128 * _MIB,
}
_ROLES = {
    "video": "video", "audio": "audio", "music": "audio",
    "image": "image", "thumbnail": "image", "evidence": "image",
    "subtitle": "subtitle", "danmaku": "danmaku",
    "comment": "comment", "comment_status": "comment",
    "dynamic": "text", "article": "text", "community": "text",
    "metadata": "metadata", "profile": "metadata", "collection": "metadata",
    "favorite": "metadata", "registry": "metadata", "other": "metadata",
}
_UNCOMPRESSED = {"video", "audio", "image"}
_ROOTS = ("bilibili/bili_23191782/", "youtube/yt_wujixuanshi/")


def _header(entry):
    info = tarfile.TarInfo(entry["member"])
    info.size = entry["length"]
    # TarInfo defaults to a regular 0644 file, epoch, uid/gid 0 and no names.
    return info.tobuf(tarfile.PAX_FORMAT, "utf-8", "strict")


def _padding(size, block=tarfile.BLOCKSIZE):
    return -size % block


def _entries(files, targets):
    groups = {}
    totals = {}
    for key, row in files.items():
        if (not key.startswith(_ROOTS) or "\\" in key or ":" in key
                or any(p in ("", ".", "..") for p in key.split("/"))
                or any(ord(c) < 32 for c in key)):
            raise ValueError(f"unsafe archive key: {key!r}")
        group = _ROLES.get(row["role"])
        size = row["size"]
        if group is None or type(size) is not int or size < 0:
            raise ValueError(f"invalid role or size: {key}")
        target = targets[group]
        totals[group] = totals.get(group, 0) + size
        if totals[group] > MAX_VOLUMES * target:
            raise ValueError(f"volume budget exceeded: {key}")
        count = max(1, (size + target - 1) // target)
        width, extra = divmod(size, count)
        prefix = hashlib.sha256(key.encode("utf-8")).hexdigest() if count > 1 else None
        position = 0
        for i in range(count):
            length = width + (i < extra)
            member = f"parts/{prefix}-{i:04d}" if prefix else f"downloads/{key}"
            groups.setdefault(group, []).append(dict(
                key=key, member=member, position=position, length=length))
            position += length
    return groups


def _sizes(used, compressed):
    size = used + 2 * tarfile.BLOCKSIZE
    size += _padding(size, tarfile.RECORDSIZE)
    # Conservative allowance above zlib's default deflate bound plus gzip.
    bound = size + size // 100 + 64 if compressed else size
    return size, bound


def plan(files: dict, *, limits: dict[str, int] | None = None) -> list[dict]:
    """Return one dict per new volume without opening sources.

    name/group, payload, tar_size, size_bound and entries describe the plan.
    size_bound is exact for TAR and an upper estimate for TAR.GZ.
    """
    targets = DEFAULT_LIMITS.copy()
    if limits is not None:
        for group, value in limits.items():
            if (group not in targets or type(value) is not int
                    or not 0 < value <= MAX_VOLUME_BYTES):
                raise ValueError(f"invalid volume target: {group}={value}")
            targets[group] = value

    result = []
    for group, entries in sorted(_entries(files, targets).items()):
        compressed = group not in _UNCOMPRESSED
        suffix = "tar.gz" if compressed else "tar"
        volumes = []
        used = []
        last = {}
        entries.sort(key=lambda e: (-e["length"], e["key"], e["position"]))
        for entry in entries:
            key, length = entry["key"], entry["length"]
            header = len(_header(entry))
            cost = header + length + _padding(length)
            # Keep split files in ascending position order across volumes.
            # This lets pack hash whole files in a single sequential pass.
            for i in range(last.get(key, 0), len(volumes)):
                if volumes[i]["payload"] + length > targets[group]:
                    continue
                if _sizes(used[i] + cost, compressed)[1] <= MAX_VOLUME_BYTES:
                    break
            else:
                if _sizes(cost, compressed)[1] > MAX_VOLUME_BYTES:
                    raise ValueError(f"single entry exceeds volume ceiling: {key}")
                if len(result) + len(volumes) >= MAX_VOLUMES:
                    raise ValueError("volume budget exceeded")
                i = len(volumes)
                volumes.append(dict(name=f"{group}-{i + 1:04d}.{suffix}",
                                    group=group, payload=0, entries=[]))
                used.append(0)
            volume = volumes[i]
            last[key] = i
            if not compressed:
                entry["offset"] = used[i] + header
            used[i] += cost
            volume["tar_size"], volume["size_bound"] = _sizes(used[i], compressed)
            volume["payload"] += length
            volume["entries"].append(entry)
        result.extend(volumes)
    return result


class _VolumeWriter:
    """Count and hash actual bytes downstream of optional gzip compression."""

    def __init__(self, out, bound):
        self.out = out
        self.bound = bound
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data):
        if self.size + len(data) > self.bound:
            raise ValueError("volume exceeded planned size")
        if self.out.write(data) != len(data):
            raise OSError("short volume write")
        self.digest.update(data)
        self.size += len(data)
        return len(data)


def _state(st):
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("source must be a regular file")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _copy_part(stream, entry, path, state, row, pending, discover=False):
    key = entry["key"]
    position, length = entry["position"], entry["length"]
    whole = pending.setdefault(key, hashlib.sha256())
    part = whole if length == row["size"] else hashlib.sha256()
    with path.open("rb") as src:
        opened = _state(os.fstat(src.fileno()))
        # On Windows stat and fstat can report different ctime semantics.
        # Compare ctime only within the same API, all other fields across both.
        if opened[:-1] != state[:-1]:
            raise ValueError(f"source changed before read: {key}")
        src.seek(position)
        remaining = length
        while remaining:
            block = src.read(min(remaining, _MIB))
            if not block:
                raise ValueError(f"short source: {key}")
            stream.write(block)
            whole.update(block)
            if part is not whole:
                part.update(block)
            remaining -= len(block)
        if _state(os.fstat(src.fileno())) != opened or _state(path.lstat()) != state:
            raise ValueError(f"source changed during read: {key}")
    if position + length == row["size"]:
        digest = pending.pop(key).hexdigest()
        if discover and row["sha256"] == "":
            row["sha256"] = digest
        if digest != row["sha256"]:
            raise ValueError(f"source SHA-256 mismatch: {key}")
    return part.hexdigest()


def _check_space(dest, needed):
    if shutil.disk_usage(dest).free < needed:
        raise OSError(errno.ENOSPC, f"insufficient space, need {needed} bytes")


def _write_tar(stream, volume, tag, files, sources, states, pending, parts, discover=False):
    used = 0
    for entry in volume["entries"]:
        key = entry["key"]
        header = _header(entry)
        stream.write(header)
        digest = _copy_part(stream, entry, sources[key], states[key], files[key], pending, discover)
        padding = _padding(entry["length"])
        stream.write(bytes(padding))
        used += len(header) + entry["length"] + padding
        part = dict(entry, release=tag, volume=volume["name"], sha256=digest)
        del part["key"]
        parts[key].append(part)
    stream.write(bytes(volume["tar_size"] - used))


def pack(files: dict, sources: dict[str, Path], dest: Path, tag: str, *,
         limits: dict[str, int] | None = None, min_free: int = 0) -> tuple[dict, list]:
    """Write a local batch to an empty directory. Return parts by key and volumes.

    All volumes remain temporary until every whole-file digest has passed.
    The caller owns release, manifest and destination directory management.
    """
    if type(min_free) is not int or min_free < 0:
        raise ValueError("invalid free space reserve")
    if any(dest.iterdir()):
        raise FileExistsError("volume destination must be empty")
    batch = plan(files, limits=limits)
    if not batch:
        return {}, []
    _check_space(dest, min_free + sum(v["size_bound"] for v in batch))
    states = {}
    for key, row in files.items():
        st = sources[key].lstat()
        if st.st_size != row["size"]:
            raise ValueError(f"source size mismatch: {key}")
        states[key] = _state(st)

    parts = {key: [] for key in files}
    volumes = []
    pending = {}
    staged = {}
    try:
        for volume in batch:
            name = volume["name"]
            _check_space(dest, min_free + volume["size_bound"])
            temp = dest / (name + ".part")
            with temp.open("xb") as out:
                staged[temp] = dest / name
                writer = _VolumeWriter(out, volume["size_bound"])
                context = (gzip.GzipFile(filename="", mode="wb", fileobj=writer,
                                         mtime=0, compresslevel=6)
                           if name.endswith(".gz") else nullcontext(writer))
                with context as stream:
                    _write_tar(stream, volume, tag, files, sources, states, pending, parts)
                out.flush()
                os.fsync(out.fileno())
                volumes.append(dict(release=tag, name=name, size=writer.size,
                                    sha256=writer.digest.hexdigest()))
        # Publish each completed file without replacing a competing writer's file.
        for temp, final in list(staged.items()):
            if os.name == "nt":
                temp.rename(final)
            else:
                os.link(temp, final)
                temp.unlink()
            del staged[temp]
    finally:
        for temp in staged:
            temp.unlink(missing_ok=True)
    return parts, volumes
