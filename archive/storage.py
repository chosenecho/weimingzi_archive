"""Filesystem boundaries for the private local library. No network, extraction or overwrites."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import unicodedata

from filing import TARGETS

_INVALID = re.compile(r'[\x00-\x1f\\:*?"<>|\ud800-\udfff]')
_DEVICE = re.compile(r"(?i)(con|nul|aux|prn|conin\$|conout\$|(?:com|lpt)[0-9¹²³])")
_RUNTIME = {".git", ".state", "cookies", "credentials", "__pycache__", "state", "logs"}
_RESERVED = {"config.yaml", "config.yml", "cookies.txt", "cookie.txt", ".env", "credentials.json",
             "failed.jsonl", "sync_report.json"}
_TEMPORARY = (".tmp", ".ytdl", ".part", ".lock", ".partial", ".db-wal", ".db-shm",
              ".sqlite-wal", ".sqlite-shm", ".crdownload", ".part-frag")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def relative(key):
    require(isinstance(key, str) and not _INVALID.search(key), "文件键包含非法字符")
    parts = key.split("/")
    for p in parts:
        require(p and not p.endswith((" ", ".")) and not _DEVICE.fullmatch(p.split(".")[0].rstrip()),
                "路径含空段、尾点、越界或设备名")
    return parts


def key_parts(key):
    pieces = relative(key)
    require(len(pieces) >= 3 and TARGETS.get(pieces[0]) == pieces[1], "归档主体不在接收范围内")
    return pieces[0], pieces[1], "/".join(pieces[2:])


def folded(value):
    return unicodedata.normalize("NFC", value).casefold()


def plain(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    require(not stat.S_ISLNK(st.st_mode) and not getattr(st, "st_file_attributes", 0) & 0x400,
            "路径中存在链接或重解析点")
    return st


def root_path(path):
    path = Path(os.path.abspath(path))
    for p in (*reversed(path.parents), path):
        plain(p)
    return path


def separate(*paths):
    for i, a in enumerate(paths):
        for b in paths[:i]:
            require(not a.is_relative_to(b) and not b.is_relative_to(a), "输入、馆藏和恢复目录必须相互独立")


def inside(root, key):
    """root has already passed root_path. Refuse links even on missing descendants."""
    path = root
    for segment in relative(key):
        path = path / segment
        plain(path)
    return path


def identity(path):
    st = plain(path)
    require(st is not None and stat.S_ISREG(st.st_mode), "文件缺失或不是常规文件")
    # Windows st_ctime is the creation time on supported Python versions.
    # POSIX ctime changes on hard linking, so use size/mtime plus device and inode there.
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
            getattr(st, "st_birthtime_ns", st.st_ctime_ns) if os.name == "nt" else 0)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as reader:
        for chunk in iter(lambda: reader.read(2**20), b""):
            h.update(chunk)
    return h.hexdigest()


def matches(path, size, sha):
    start = identity(path)
    return start[2] == size and digest(path) == sha and identity(path) == start


def excluded(key):
    _, _, rel = key_parts(key)
    nodes = rel.lower().split("/")
    filename = nodes[-1]
    if set(nodes[:-1]) & _RUNTIME or filename in _RESERVED:
        return "runtime"
    if filename.endswith(_TEMPORARY) or re.search(r"\.part-frag\d+$", filename):
        return "temporary"
    if re.fullmatch(r"tmp[a-z0-9_]{8}/audio\.m4a", rel, re.I):
        return "temporary"
    if filename.endswith((".db", ".sqlite", ".sqlite3", ".log")):
        return "runtime"
    return None


def inventory(source, selected=None):
    """No traversal of other targets. An explicit list inspects only those paths."""
    files, skipped = {}, []
    def add(key, path):
        reason = excluded(key)
        if reason:
            skipped.append((key, reason))
        else:
            files[key] = identity(path)
    if selected is not None:
        spelling = {}
        for key in sorted(set(selected)):
            key_parts(key)
            path = inside(source, key)
            folder = source
            for part in key.split("/"):
                if folder not in spelling:
                    spelling[folder] = {p.name for p in folder.iterdir()}
                require(part in spelling[folder], "交付键不存在或大小写不一致")
                folder = folder / part
            add(key, path)
        return files, skipped

    queue = [(source, "")]
    while queue:
        folder, parent = queue.pop()
        for p in folder.iterdir():
            key = parent + p.name
            pieces = relative(key)
            st = plain(p)
            require(st is not None, "盘点期间文件消失")
            if (pieces[0] not in TARGETS or (len(pieces) >= 2 and TARGETS[pieces[0]] != pieces[1])):
                skipped.append((key, "foreign"))
            elif stat.S_ISDIR(st.st_mode):
                if p.name.lower() in _RUNTIME:
                    skipped.append((key, "runtime"))
                else:
                    queue.append((p, key + "/"))
            elif len(pieces) < 3:
                skipped.append((key, "outside_target"))
            else:
                add(key, p)
    return files, skipped


def materialize(source, destination, size, sha, *, link=False):
    """Create a new name only. A link never receives writes or attribute changes."""
    require(plain(destination) is None, "成品路径已存在，拒绝覆盖")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if link:
        require(source.stat().st_dev == destination.parent.stat().st_dev, "硬链接要求同卷，未自动复制大文件")
        os.link(source, destination)
        require(os.path.samefile(source, destination), "硬链接文件身份不一致")
        return
    # Only publish our private temp file after verifying all bytes.
    temp = None
    try:
        with source.open("rb") as reader, tempfile.NamedTemporaryFile(
                dir=destination.parent, prefix=".receiving-", suffix=".tmp", delete=False) as out:
            temp = Path(out.name)
            h = hashlib.sha256()
            for chunk in iter(lambda: reader.read(2**20), b""):
                h.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
            require(out.tell() == size and h.hexdigest() == sha, "复制期间内容发生变化")
        if os.name == "nt":
            temp.rename(destination)
            temp = None
        else:
            os.link(temp, destination)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


@contextmanager
def single_writer(folder):
    """OS-released lock, independent of the read-only source and of publishing."""
    path = inside(folder, ".writer")
    if path.exists():
        require(path.stat().st_nlink == 1, "锁文件不可共享")
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
