"""Offline selection and verified restore. Never extract TAR paths to disk.

The caller authenticates the snapshot. Use an exclusively managed destination
during a run. A partial file lives in output/.archive-restore on the same disk.
Only multipart checkpoints survive an ordinary error. Resumption rehashes them.
"""

import gzip
import hashlib
import os
import re
import shutil
import stat
import tarfile
import tempfile
import unicodedata
import zlib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path


_TARGETS = {("bilibili", "bili_23191782"), ("youtube", "yt_wujixuanshi")}
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.I)
_BLOCK = 512
_CHUNK = 1024 * 1024
_MAX_TAR = 2 * 1024**3


def select_files(files: dict, items: list, *, ids=(), roles=(), languages=(),
                 platforms=(), targets=(), paths=(), all_files=False) -> list[str]:
    """Union within each filter, intersection across filters. No implicit --all."""
    ids, roles, languages, platforms, targets, paths = (
        {values} if isinstance(values, str) else set(values)
        for values in (ids, roles, languages, platforms, targets, paths)
    )
    if not any((all_files, ids, roles, languages, platforms, targets, paths)):
        return []
    candidates = files.keys() & paths if paths else files.keys()
    if ids:
        index = {(i["platform"], i["target_id"], i["kind"], i["id"]): i for i in items}
        todo = [k for k in index if k[3] in ids]
        seen, linked = set(), set()
        while todo:
            k = todo.pop()
            if k in seen:
                continue
            seen.add(k)
            if k not in index:
                raise ValueError(f"Missing linked item: {k}")
            item = index[k]
            linked.update(item["files"])
            todo.extend((*k[:2], link["kind"], link["id"]) for link in item.get("links", ()))
        candidates = candidates & linked
    return sorted(k for k in candidates
                  if (not roles or files[k]["role"] in roles)
                  and (not languages or files[k].get("language", "") in languages)
                  and (not platforms or files[k]["platform"] in platforms)
                  and (not targets or files[k]["target_id"] in targets))


def omitted_files(files: dict, items: list, selected, *, ids=(), platforms=(), targets=()):
    """Describe companions excluded by the filters, without acquiring their data."""
    chosen = set(selected)
    if not chosen or chosen == files.keys():
        return []
    if ids:
        # Work selections include child parts and shared material. Reapply only
        # the owner scope, leaving out the language, type and exact-path filters.
        related = set(select_files(files, items, ids=ids, platforms=platforms, targets=targets))
    else:
        # A path can be shared by several objects. List their direct files only.
        related = set()
        for item in items:
            if not chosen.isdisjoint(item["files"]):
                related.update(item["files"])
    return sorted(related - chosen)


def _safe(name, *, single=False):
    if not isinstance(name, str) or (single and "/" in name):
        raise ValueError(f"Invalid name: {name!r}")
    for part in name.split("/"):
        if (not part or part.endswith((" ", ".")) or
                re.search(r'[\x00-\x1f<>:"\\|?*\ud800-\udfff]', part) or
                _DEVICE.fullmatch(part.split(".", 1)[0].rstrip())):
            raise ValueError(f"Unsafe path: {name!r}")


def _fold(name):
    return unicodedata.normalize("NFC", name).casefold()


def _register(names, key):
    """Detect directory aliases as well as file/file and file/directory collisions."""
    parts = key.split("/")
    for i, part in enumerate(parts):
        leaf = i == len(parts) - 1
        original, children = names.setdefault(_fold(part), (part, None if leaf else {}))
        if original != part or leaf != (children is None):
            raise ValueError(f"Path collision: {key}")
        names = children


def _stat(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if reparse or not expected(info.st_mode) or (not directory and info.st_nlink != 1):
        raise ValueError(f"Unsafe file or directory: {path}")
    return info


def _root(path):
    path = Path(path)
    if ".." in path.parts:
        raise ValueError(f"Unsafe root: {path}")
    path = path.absolute()
    for parent in reversed(path.parents):
        _stat(parent, directory=True)
    _stat(path, directory=True)
    return path


def _lookup(path, root, cache):
    """Inspect existing spelling once per directory, including on case-sensitive hosts."""
    parent = root
    for part in path.relative_to(root).parts:
        if parent not in cache:
            entries = defaultdict(list)
            if _stat(parent, directory=True):
                for entry in parent.iterdir():
                    entries[_fold(entry.name)].append(entry.name)
            cache[parent] = entries
        matches = cache[parent].get(_fold(part))
        parent = parent / part
        if matches and matches != [part]:
            raise ValueError(f"Case or Unicode collision: {parent}")
        info = _stat(parent, directory=parent != path)
        if not info:
            return None
        if not matches:
            raise ValueError(f"Unexpected path alias: {parent}")
    return info


def _number(value):
    if type(value) is not int or value < 0:
        raise ValueError(f"Invalid byte count: {value!r}")
    return value


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("Invalid SHA-256")


def _entries(files, keys):
    names = {}
    for key in sorted(set(keys)):
        _safe(key)
        row = files.get(key)
        if (not row or (row["platform"], row["target_id"]) not in _TARGETS or
                key != "/".join((row["platform"], row["target_id"], row["path"]))):
            raise ValueError(f"Unknown file: {key}")
        _register(names, key)
        _number(row["size"])
        _digest(row["sha256"])
        yield key, row


def _volume_index(volumes):
    result, names = {}, {}
    for volume in volumes:
        tag, name = volume["release"], volume["name"]
        _safe(tag, single=True)
        _safe(name, single=True)
        ref = f"{tag}/{name}"
        _register(names, ref)
        if ref in result or not name.endswith((".tar", ".tar.gz")):
            raise ValueError(f"Invalid or duplicate volume: {ref}")
        _number(volume["size"])
        _digest(volume["sha256"])
        result[ref] = volume
    return result


def _parts(key, row, index):
    cursor = 0
    for part in row["parts"]:
        tag, name = part["release"], part["volume"]
        _safe(tag, single=True)
        _safe(name, single=True)
        _safe(part["member"])
        ref = f"{tag}/{name}"
        size = _number(part["length"])
        _digest(part["sha256"])
        if (ref not in index or _number(part["position"]) != cursor or
                not size and (row["size"] or len(row["parts"]) != 1)):
            raise ValueError(f"Invalid part sequence or volume: {key} {ref}")
        if name.endswith(".tar"):
            offset = _number(part.get("offset"))
            if offset < _BLOCK or offset % _BLOCK or offset + size > index[ref]["size"]:
                raise ValueError(f"Invalid TAR coordinates: {key} {ref}")
        elif "offset" in part:
            raise ValueError(f"Compressed member has offset: {key} {ref}")
        cursor += size
        yield ref, part
    if cursor != row["size"]:
        raise ValueError(f"Incorrect total length: {key}")


def _chunks(stream, length):
    while length:
        data = stream.read(min(length, _CHUNK))
        if not data:
            raise ValueError("Unexpected end of data")
        length -= len(data)
        yield data


def _hash(stream, length):
    digest = hashlib.sha256()
    for data in _chunks(stream, length):
        digest.update(data)
    return digest.hexdigest()


def _matches(path, row):
    with path.open("rb") as stream:
        return (os.fstat(stream.fileno()).st_size == row["size"] and
                _hash(stream, row["size"]) == row["sha256"] and not stream.read(1))


def _check_volume(stream, volume):
    if _hash(stream, volume["size"]) != volume["sha256"] or stream.read(1):
        raise ValueError(f"Volume SHA-256 mismatch: {volume['release']}/{volume['name']}")
    stream.seek(0)


def verify_volumes(store: Path, volumes: list) -> dict:
    """Hash every supplied asset in full, including unselected members and padding."""
    root, index, cache = _root(store), _volume_index(volumes), {}
    for ref, volume in index.items():
        path = root / ref
        info = _lookup(path, root, cache)
        if not info or info.st_size != volume["size"]:
            raise ValueError(f"Missing or wrong-sized volume: {ref}")
        with path.open("rb") as stream:
            _check_volume(stream, volume)
    return {"verified_volumes": sorted(index), "bytes": sum(v["size"] for v in volumes)}


def verify(files: dict, keys: list, output: Path) -> dict:
    """Verify requested files. For a full snapshot also report unlisted paths."""
    root, cache, checked = _root(output), {}, []
    for key, row in _entries(files, keys):
        path = root / "downloads" / key
        if not _lookup(path, root, cache) or not _matches(path, row):
            raise ValueError(f"Missing or mismatched file: {key}")
        checked.append(key)
    extra = []
    base = root / "downloads"
    if len(checked) == len(files) and _stat(base, directory=True):
        todo = [base]
        while todo:
            for child in todo.pop().iterdir():
                if stat.S_ISDIR(child.lstat().st_mode):
                    _stat(child, directory=True)
                    todo.append(child)
                else:
                    key = child.relative_to(base).as_posix()
                    if key not in files:
                        extra.append(key)
    return {"verified_files": len(checked), "bytes": sum(files[k]["size"] for k in checked),
            "extra": sorted(extra)}


@dataclass
class _Target:
    key: str
    row: dict
    dest: Path
    stage: Path
    ready: set = field(default_factory=set)
    temp: Path | None = None

    def checkpoint(self):
        token = hashlib.sha256((self.key + "\0" + self.row["sha256"]).encode()).hexdigest()
        return self.stage / (token + ".resume")

    def resume(self):
        """Only trust recorded, completed parts after rehashing their actual bytes."""
        if len(self.row["parts"]) < 2:
            return 0
        record = self.checkpoint()
        info = _stat(record)
        if not info:
            return 0
        if info.st_size > 4096 + 64 * len(self.row["parts"]):
            raise ValueError(f"Oversized checkpoint: {record}")
        identity, *positions = record.read_text(encoding="ascii").splitlines() or [""]
        self.temp = record.with_suffix(".part")
        info = _stat(self.temp)
        if (not info or identity != f"{info.st_dev}:{info.st_ino}" or
                info.st_size > self.row["size"]):
            raise ValueError(f"Invalid checkpoint: {record}")
        saved = set(positions)
        reused = 0
        with self.temp.open("rb") as stream:
            for part in self.row["parts"]:
                start, length = part["position"], part["length"]
                if str(start) in saved and start + length <= info.st_size:
                    stream.seek(start)
                    if _hash(stream, length) == part["sha256"]:
                        self.ready.add(start)
                        reused += length
        return reused

    def create(self):
        if self.temp is not None:
            return
        if len(self.row["parts"]) < 2:
            fd, name = tempfile.mkstemp(dir=self.stage, suffix=".part")
            os.close(fd)
            self.temp = Path(name)
        else:
            record = self.checkpoint()
            temp = record.with_suffix(".part")
            with temp.open("xb") as stream:
                info = os.fstat(stream.fileno())
            try:
                marker = record.open("x", encoding="ascii")
                try:
                    with marker:
                        marker.write(f"{info.st_dev}:{info.st_ino}\n")
                except OSError:
                    record.unlink()
                    raise
            except OSError:
                temp.unlink()
                raise
            self.temp = temp

    def complete(self, positions):
        """Called only after the entire volume structure and selected hashes passed."""
        self.ready.update(positions)
        if len(self.row["parts"]) > 1:
            with self.checkpoint().open("a", encoding="ascii") as out:
                for start in positions:
                    out.write(f"{start}\n")
        if len(self.ready) != len(self.row["parts"]):
            return False
        self.create()
        if not _stat(self.temp) or not _matches(self.temp, self.row):
            raise ValueError(f"File SHA-256 mismatch: {self.key}")
        _root(self.dest.parent).mkdir(parents=True, exist_ok=True)
        # Never replace an existing destination, even if it appeared after planning.
        if os.name == "nt":
            self.temp.rename(self.dest)
        else:
            os.link(self.temp, self.dest)
            self.temp.unlink()
        self.temp = None
        if len(self.row["parts"]) > 1:
            self.checkpoint().unlink()
        return True


def _free(root):
    while not _stat(root, directory=True):
        if root == root.parent:
            raise OSError(f"Storage unavailable: {root}")
        root = root.parent
    return shutil.disk_usage(root).free


def _plan(store, files, volumes, keys, output):
    root, index = _root(output), _volume_index(volumes)
    stage = root / ".archive-restore"
    _stat(stage, directory=True)
    cache, targets, conflicts, reused = {}, {}, [], []
    groups = defaultdict(dict)
    total = reusable = resumed = conflict_bytes = 0
    selected = []
    for key, row in _entries(files, keys):
        selected.append(key)
        total += row["size"]
        parts = list(_parts(key, row, index))
        dest = root / "downloads" / key
        info = _lookup(dest, root, cache)
        if info:
            if _matches(dest, row):
                reused.append(key)
                reusable += row["size"]
            else:
                conflicts.append(key)
                conflict_bytes += info.st_size
            continue
        target = targets[key] = _Target(key, row, dest, stage)
        resumed += target.resume()
        for ref, part in parts:
            if part["position"] in target.ready:
                continue
            member = part["member"]
            original, jobs = groups[ref].setdefault(member, (part, []))
            for field_name in ("offset", "length", "sha256"):
                if original.get(field_name) != part.get(field_name):
                    raise ValueError(f"Conflicting references: {ref} {member}")
            jobs.append((target, part["position"]))

    missing, wrong_size = [], []
    minimum = fallback = 0
    if groups:
        store = _root(store)
    for ref, members in groups.items():
        size = index[ref]["size"]
        fallback += size
        minimum += size if ref.endswith(".gz") else sum(p["length"] for p, _ in members.values())
        info = _lookup(store / ref, store, cache)
        if not info:
            missing.append(ref)
        elif info.st_size != size:
            wrong_size.append(ref)
    report = {
        "keys": selected, "files": len(selected), "bytes": total,
        "reused_files": len(reused), "reused_bytes": reusable + resumed, "resume_bytes": resumed,
        "required_bytes": total - reusable - resumed, "free_bytes": _free(root),
        "conflicts": conflicts, "conflict_bytes": conflict_bytes,
        "volumes": sorted(groups), "missing_volumes": missing, "wrong_size_volumes": wrong_size,
        "minimum_bytes": minimum, "fallback_bytes": fallback,
    }
    return report, targets, groups, index


def preview(store: Path, files: dict, volumes: list, keys: list, output: Path) -> dict:
    """No writes or volume reads. 'volumes' lists required release/name pairs.

    minimum_bytes counts unique TAR payloads plus complete compressed volumes.
    fallback_bytes counts complete volumes. required_bytes is additional logical
    output space, excluding filesystem overhead and the caller's reserve.
    """
    return _plan(store, files, volumes, keys, output)[0]



def _pax_path(payload):
    """Read only bounded local PAX records. Never interpret sparse files or links."""
    path = None
    while payload:
        length, sep, _ = payload.partition(b" ")
        if not sep or len(length) > 8 or not length.isdigit():
            raise ValueError("Invalid PAX record")
        size = int(length)
        if size <= len(length) + 3 or size > len(payload) or payload[size - 1] != 10:
            raise ValueError("Invalid PAX length")
        key, sep, value = payload[len(length) + 1:size - 1].partition(b"=")
        if not sep:
            raise ValueError("Malformed PAX attribute")
        if key == b"path" and path is None and value:
            path = value.decode("utf-8")
        elif key not in (b"mtime", b"atime", b"ctime", b"uid", b"gid", b"uname", b"gname"):
            raise ValueError(f"Unsupported PAX attribute: {key!r}")
        payload = payload[size:]
    return path


def _allow_space(path, size, reserve):
    if reserve and _free(path) < size + reserve:
        raise OSError(f"Not enough disk space to maintain {reserve} free bytes")


def _copy_part(stream, part, jobs, reserve):
    # One source read even when several paths reference the very same member.
    for target, _ in jobs:
        target.create()
    first, position = jobs[0]
    digest = hashlib.sha256()
    with first.temp.open("r+b") as out:
        out.seek(position)
        written = 0
        for data in _chunks(stream, part["length"]):
            _allow_space(first.stage, len(data) * len(jobs), reserve)
            digest.update(data)
            out.write(data)
            for target, start in jobs[1:]:
                with target.temp.open("r+b") as other:
                    other.seek(start + written)
                    other.write(data)
            written += len(data)
    if digest.hexdigest() != part["sha256"]:
        raise ValueError(f"Part SHA-256 mismatch: {first.key} {part['member']}")


def _scan(stream, members, compressed, volume_size, reserve):
    """Walk actual headers, seeking across unrelated bodies in an uncompressed TAR."""
    seen, names, matched = set(), {}, set()
    pax = None
    read_bytes = 0
    limit = _MAX_TAR if compressed else volume_size
    while True:
        header = stream.read(_BLOCK)
        read_bytes += len(header)
        if len(header) != _BLOCK or stream.tell() > limit:
            raise ValueError("Truncated or oversized TAR")
        if header == bytes(_BLOCK):
            if pax is not None or stream.read(_BLOCK) != bytes(_BLOCK):
                raise ValueError("Invalid TAR ending")
            read_bytes += _BLOCK
            # Check gzip trailer and limit trailing block padding.
            if compressed:
                tail = stream.read(65537)
                if len(tail) > 65536 or any(tail) or stream.tell() > limit:
                    raise ValueError("Invalid compressed TAR padding")
            break
        info = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
        padding = -info.size % _BLOCK
        offset = stream.tell()
        if info.size < 0 or offset + info.size + padding > limit:
            raise ValueError("TAR member outside volume")
        if info.type == tarfile.XHDTYPE:
            if pax is not None or not 0 < info.size <= 65536:
                raise ValueError("Invalid PAX header")
            payload = stream.read(info.size + padding)
            read_bytes += len(payload)
            if len(payload) != info.size + padding:
                raise ValueError("Truncated PAX header")
            pax = _pax_path(payload[:info.size]) or ""
            continue
        if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or info.linkname:
            raise ValueError(f"Non-regular TAR member: {info.name}")
        name, pax = pax or info.name, None
        _safe(name)
        _register(names, name)
        if name in seen:
            raise ValueError(f"Duplicate TAR member: {name}")
        seen.add(name)
        if name in members:
            part, jobs = members[name]
            if info.size != part["length"] or (not compressed and offset != part["offset"]):
                raise ValueError(f"Wrong coordinates: {name}")
            _copy_part(stream, part, jobs, reserve)
            matched.add(name)
            read_bytes += info.size
        # No extract(), no use of member names as output paths.
        stream.seek(offset + info.size + padding)
    if members.keys() - matched:
        raise ValueError(f"Missing TAR member: {min(members.keys() - matched)}")
    return read_bytes


def _read_volume(path, volume, members, reserve):
    _root(path.parent)
    info = _stat(path)
    if not info or info.st_size != volume["size"]:
        raise ValueError("Missing or wrong-sized volume")
    with path.open("rb") as stream:
        if path.name.endswith(".tar.gz"):
            _check_volume(stream, volume)
            with gzip.GzipFile(fileobj=stream, mode="rb") as uncompressed:
                _scan(uncompressed, members, True, info.st_size, reserve)
            return info.st_size * 2  # hash pass and decompression pass
        return _scan(stream, members, False, info.st_size, reserve)


def restore(store: Path, files: dict, volumes: list, keys: list, output: Path, *,
            min_free: int = 0) -> dict:
    """Return the plan plus work done. read_bytes counts logical volume reads,
    including headers and both passes over gzip assets. Only verified_volumes
    received a full SHA-256 check. Use verify_volumes for the whole store.
    """
    _number(min_free)
    report, targets, groups, index = _plan(store, files, volumes, keys, output)
    for problem in ("conflicts", "missing_volumes", "wrong_size_volumes"):
        if report[problem]:
            raise ValueError(f"{problem}: {report[problem][0]}")
    report.update(restored_files=0, volumes_read=0, read_bytes=0,
                  verified_volumes=[], range_volumes=[])
    if not targets:
        return report
    if report["free_bytes"] < report["required_bytes"] + min_free:
        raise OSError("Insufficient free space for restore")
    stage = next(iter(targets.values())).stage
    stage.mkdir(parents=True, exist_ok=True)
    _stat(stage, directory=True)
    try:
        for target in targets.values():
            if len(target.ready) == len(target.row["parts"]):
                report["restored_files"] += target.complete([])
        for ref, members in groups.items():
            pending = defaultdict(list)
            for _, jobs in members.values():
                for target, start in jobs:
                    pending[target.key].append(start)
            try:
                report["read_bytes"] += _read_volume(
                    Path(store).absolute() / ref, index[ref], members, min_free)
                report["volumes_read"] += 1
                category = "verified_volumes" if ref.endswith(".gz") else "range_volumes"
                report[category].append(ref)
                for key, positions in pending.items():
                    report["restored_files"] += targets[key].complete(positions)
            except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile, ValueError) as exc:
                raise ValueError(f"{ref} ({next(iter(pending))}): {exc}") from exc
    finally:
        for target in targets.values():
            if target.temp and len(target.row["parts"]) < 2:
                target.temp.unlink(missing_ok=True)
    return report

