"""Local, self-contained snapshots. The registry is the trust anchor, not a download history."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import stat
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator

CONTRACT = "6151f0fa4bb7ce8dcb2d60a926e35dd154aeb469b26cb6cc05c241705899a90f"
TARGETS = {"bilibili": "bili_23191782", "youtube": "yt_wujixuanshi"}
ROLES = frozenset("video audio music subtitle danmaku thumbnail metadata profile collection favorite "
                  "dynamic article comment comment_status community image registry evidence other".split())
FORMAT = "weimingzi.archive/1"
MAX_ASSETS = 900
MAX_VOLUME = 1900 * 1024**2
_TAG = re.compile(r"archive-(base|delta)-([0-9]{4}\.[0-9]{2}\.[0-9]{2})(?:-([2-9]|[1-9][0-9]+))?")
_HASH = re.compile(r"[0-9a-f]{64}")
_DEVICE = re.compile(r"(?:con|aux|nul|prn|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)(?:\..*)?", re.I)
_UNSAFE = re.compile(r'[\x00-\x1f\x7f\\:*?"<>|]')
RESERVED = {"manifest.json", "files.jsonl.gz", "items.jsonl.gz", "changes.jsonl.gz",
            "FORMAT.md", "SHA256SUMS.txt"}


def require(ok, message: str) -> None:
    if not ok:
        raise ValueError(message)


def tag_order(tag: str):
    m = _TAG.fullmatch(tag) if isinstance(tag, str) else None
    require(m, "版本号须形如 archive-base-2026.12.28 或 archive-delta-2026.12.29-2")
    return datetime.strptime(m[2], "%Y.%m.%d").date(), int(m[3] or 1)


def safe_parts(path: str) -> list[str]:
    require(isinstance(path, str) and path and not _UNSAFE.search(path), "不安全的相对路径")
    parts = path.split("/")
    require(all(x and not x.endswith((" ", ".")) and not _DEVICE.fullmatch(x.split(".", 1)[0].rstrip())
                and not re.search(r"[\ud800-\udfff]", x) for x in parts),
            "不允许空路径段、越界、设备名或尾点")
    return parts


def split_key(key: str) -> tuple[str, str, str]:
    parts = safe_parts(key)
    require(len(parts) >= 3 and TARGETS.get(parts[0]) == parts[1], "归档主体或文件键错误")
    return parts[0], parts[1], "/".join(parts[2:])


def file_key(row: dict) -> str:
    key = f"{row['platform']}/{row['target_id']}/{row['path']}"
    require(split_key(key) == (row["platform"], row["target_id"], row["path"]), "文件键不一致")
    return key


def linklike(path: Path) -> bool:
    try:
        mode = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(mode.st_mode) or bool(getattr(mode, "st_file_attributes", 0) & 0x400)


def direct(path: Path) -> Path:
    """Refuse symlink/junction traversal, also for not-yet-created output paths."""
    path = Path(os.path.abspath(path))
    for ancestor in (*reversed(path.parents), path):
        require(not linklike(ancestor), "路径不能经过链接或重解析点")
    return path


def disjoint(*paths: Path):
    roots = [direct(p) for p in paths]
    for i, root in enumerate(roots):
        for other in roots[:i]:
            require(not root.is_relative_to(other) and not other.is_relative_to(root),
                    "输入、工作存储与输出目录不得相同或嵌套")


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(2**20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8") + b"\n"


def _unique(pairs):
    obj = {}
    for k, v in pairs:
        require(k not in obj, "JSON 含有重复键")
        obj[k] = v
    return obj


def decode(data):
    def invalid(_):
        raise ValueError("JSON 含有非有限数值")
    return json.loads(data, object_pairs_hook=_unique, parse_constant=invalid)


def _descriptor(path: Path):
    return {"size": path.stat().st_size, "sha256": sha(path)}


def _check_descriptor(row):
    require(type(row["size"]) is int and 0 <= row["size"] < 2**63
            and _HASH.fullmatch(row["sha256"]), "长度或 SHA-256 非法")


def _verify(path: Path, ref):
    _check_descriptor(ref)
    require(not linklike(path) and path.is_file() and path.stat().st_size == ref["size"]
            and sha(path) == ref["sha256"], f"缺少文件或校验失败 {path.name}")


def _write_table(path: Path, rows) -> dict:
    with path.open("xb") as file:
        with gzip.GzipFile(filename="", mode="wb", fileobj=file, mtime=0, compresslevel=6) as out:
            for row in rows:
                out.write(canonical(row))
    return _descriptor(path)


def _read_table(folder, name, ref, count):
    _verify(folder / name, ref)
    require(type(count) is int and 0 <= count <= 10_000_000, "清单行数非法")
    consumed = 0
    with gzip.open(folder / name, "rb") as f:
        for _ in range(count):
            line = f.readline(32 * 1024**2)
            consumed += len(line)
            require(line.endswith(b"\n") and consumed <= 2**31, "清单截断或超出限制")
            obj = decode(line)
            require(isinstance(obj, dict), "清单行不是对象")
            yield obj
        require(not f.read(1), "清单存在额外行")


def item_key(item: dict):
    platform, target = item["platform"], item["target_id"]
    require(platform in TARGETS and TARGETS[platform] == target, "对象归属错误")
    require(all(isinstance(item[k], str) and item[k] for k in ("kind", "id")), "对象标识非法")
    return platform, target, item["kind"], item["id"]


def validate_items(files, items):
    keys = {item_key(x) for x in items}
    require(len(keys) == len(items), "对象键重复")
    edges = {}
    for it in items:
        key = item_key(it)
        refs = it["files"]
        require(isinstance(refs, list) and all(p in files and p.startswith("/".join(key[:2]) + "/")
                                                for p in refs), "对象文件缺失或跨目标")
        children = [(*key[:2], child["kind"], child["id"]) for child in it.get("links", [])]
        require(all(c in keys for c in children), "关联对象缺失")
        edges[key] = children
    # Iterative topological walk, without recursion on untrusted input.
    incoming = dict.fromkeys(keys, 0)
    for children in edges.values():
        for c in children:
            incoming[c] += 1
    ready = [k for k in keys if incoming[k] == 0]
    while ready:
        for c in edges[ready.pop()]:
            incoming[c] -= 1
            if not incoming[c]:
                ready.append(c)
    require(not any(incoming.values()), "对象包含关系有环")


def _validate_files(files: dict):
    seen, folders = set(), {}
    for key, row in files.items():
        require(key == file_key(row) and row["role"] in ROLES and isinstance(row["redacted"], bool)
                and isinstance(row.get("language", ""), str), "文件条目不合法")
        _check_descriptor(row)
        folded = unicodedata.normalize("NFC", key).casefold()
        require(folded not in seen and folded not in folders, "文件名或目录冲突")
        seen.add(folded)
        parent, spelling = folded, key
        while "/" in parent:
            parent = parent.rsplit("/", 1)[0]
            spelling = spelling.rsplit("/", 1)[0]
            require(parent not in seen and folders.setdefault(parent, spelling) == spelling,
                    "文件与目录重名或目录拼写冲突")


def validate_layout(manifest, files, items):
    """Validate the complete address space, including unselected files."""
    tag = manifest["tag"]
    base = manifest["base"]
    parent = manifest["parent"]
    require(manifest["format"] == FORMAT and base.startswith("archive-base-"), "格式或基线错误")
    require(tag_order(base) <= tag_order(tag), "基线日期无效")
    require(manifest["date"] == tag_order(tag)[0].isoformat()
            and _HASH.fullmatch(manifest["contract_sha256"]), "快照日期或输入契约摘要不符")
    if tag.startswith("archive-base-"):
        require(base == tag and parent is None, "基线引用了其他版本")
    else:
        require(tag_order(base) <= tag_order(parent) < tag_order(tag), "父版本顺序错误")
        require(parent == base or parent.startswith("archive-delta-"), "父版本不属于该链")
    chain = manifest["lineage"]
    require(isinstance(chain, list) and chain and chain[0] == base and chain[-1] == tag,
            "版本链首尾不符")
    require((chain[-2] if len(chain) > 1 else None) == parent, "父版本不符")
    require(all(b.startswith("archive-delta-") and tag_order(a) < tag_order(b)
                for a, b in zip(chain, chain[1:])), "版本链重复或顺序异常")
    _validate_files(files)
    validate_items(files, items)
    require(sum(v["release"] == tag for v in manifest["volumes"]) + (6 if parent else 5)
            <= MAX_ASSETS, "本版新增卷超过附件预算")
    volumes = {}
    for v in manifest["volumes"]:
        key = (v["release"], v["name"])
        _check_descriptor(v)
        require(v["release"] in chain and 0 < v["size"] <= MAX_VOLUME
                and re.fullmatch(r"[a-z0-9][a-z0-9_-]*\.tar(?:\.gz)?", v["name"])
                and key not in volumes, "非法或重复的卷")
        safe_parts(v["name"])
        volumes[key] = v
    members, used, ranges = {}, set(), {}
    for row in files.values():
        cursor = 0
        require(isinstance(row["parts"], list) and row["parts"], "缺少分段")
        for part in row["parts"]:
            loc = (part["release"], part["volume"])
            require(loc in volumes, "文件引用未声明的卷")
            used.add(loc)
            safe_parts(part["member"])
            size = part["length"]
            require(type(size) is int and (size > 0 or (size == row["size"] == 0 and len(row["parts"]) == 1))
                    and type(part["position"]) is int and part["position"] == cursor
                    and _HASH.fullmatch(part["sha256"]), "分段长度、顺序或摘要非法")
            cursor += size
            address = loc + (part["member"],)
            previous = members.get(address)
            require(previous is None or previous == part, "同一卷成员存在不同坐标")
            members[address] = part
            if loc[1].endswith(".tar"):
                offset = part["offset"]
                require(type(offset) is int and offset >= 512 and offset % 512 == 0
                        and offset + size <= volumes[loc]["size"], "卷内偏移越界")
                if previous is None:
                    ranges.setdefault(loc, []).append((offset, offset + size))
            else:
                require("offset" not in part, "压缩卷不能声明绝对偏移")
        require(cursor == row["size"], "分段总长不等于文件长度")
        if len(row["parts"]) == 1:
            require(row["sha256"] == row["parts"][0]["sha256"], "单段摘要与文件不一致")
    for spans in ranges.values():
        spans.sort()
        require(all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), "卷内成员重叠")
    require(used == volumes.keys(), "存在未引用的卷")
    require(len(files) == manifest["files"] and len(items) == manifest["items"]
            and sum(r["size"] for r in files.values()) == manifest["bytes"], "清单总数不符")


@dataclass(frozen=True)
class Snapshot:
    manifest: dict
    files: dict
    items: list
    digest: str

    @property
    def tag(self) -> str:
        return self.manifest["tag"]

    @property
    def volumes(self) -> list:
        return self.manifest["volumes"]


def registry(store: Path):
    root = direct(store / "catalog")
    fp = direct(root / "releases.json")
    if not fp.exists():
        return {"format": FORMAT, "latest": None, "versions": []}
    require(fp.is_file() and fp.stat().st_size < 8 * 1024**2, "版本索引不合法")
    doc = decode(fp.read_bytes())
    require(doc["format"] == FORMAT and isinstance(doc["versions"], list), "未知版本索引")
    prev = base = None
    for v in doc["versions"]:
        tag = v["tag"]
        tag_order(tag)
        require(not prev or tag_order(prev) < tag_order(tag), "登记顺序错误")
        if tag.startswith("archive-base-"):
            base = tag
        require(v["base"] == base and base and v["parent"] == (None if tag == base else prev)
                and _HASH.fullmatch(v["sha256"]), "版本链登记不一致")
        prev = tag
    require(doc["latest"] == prev, "推荐版本未登记")
    return doc


def load(store: Path, tag: str | None = None, *, digest: str | None = None) -> Snapshot:
    """Read only the selected snapshot. A pinned digest also works without the Git catalog."""
    known = None
    if digest is None:
        reg = registry(store)
        tag = tag or reg["latest"]
        known = next((v for v in reg["versions"] if v["tag"] == tag), None)
        require(known is not None, "未登记的本地版本")
        digest = known["sha256"]
    tag_order(tag)
    path = direct(store / tag / "manifest.json")
    require(_HASH.fullmatch(digest) and path.is_file() and path.stat().st_size <= 32 * 1024**2
            and sha(path) == digest, "清单摘要不符")
    manifest = decode(path.read_bytes())
    require(manifest["tag"] == tag, "版本与清单不符")
    if known:
        require(all(known[k] == manifest[k] for k in ("parent", "base", "files", "items", "bytes")),
                "索引与清单统计不符")
        require(manifest["lineage"] == [v["tag"] for v in reg["versions"]
                                        if v["base"] == known["base"] and tag_order(v["tag"]) <= tag_order(tag)],
                "快照引用了未登记的历史")
    tables = manifest["tables"]
    files, folder = {}, path.parent
    for f in _read_table(folder, "files.jsonl.gz", tables["files.jsonl.gz"], manifest["files"]):
        key = file_key(f)
        require(key not in files, "重复的文件键")
        files[key] = f
    items = list(_read_table(folder, "items.jsonl.gz", tables["items.jsonl.gz"], manifest["items"]))
    validate_layout(manifest, files, items)
    return Snapshot(manifest, files, items, digest)


def _diff(previous, current, scope: str):
    for key in sorted(previous.keys() | current.keys()):
        if previous.get(key) != current.get(key):
            action = "withdraw" if key not in current else "add" if key not in previous else "replace"
            yield {"scope": scope, "action": action, "key": key}


def _fingerprint(row):
    return row["role"], row["size"], row["sha256"]


def _dependencies(store, parent, active):
    used = {(p["release"], p["volume"]) for row in active.values() for p in row["parts"]}
    for v in parent.volumes:
        if (v["release"], v["name"]) in used:
            path = direct(store / v["release"] / v["name"])
            require(path.is_file() and path.stat().st_size == v["size"], "依赖卷缺失或长度不符")
            yield v


def _resolve(files, parent):
    """Reuse whole-file addresses within the same role, preserving every path."""
    earlier = {}
    if parent:
        for f in parent.files.values():
            earlier[_fingerprint(f)] = f["parts"]
    pending, aliases, written, result = {}, {}, {}, {}
    for key in sorted(files):
        row = dict(files[key])
        identity = _fingerprint(row)
        if identity in earlier:
            row["parts"] = earlier[identity]
        elif identity in written:
            aliases[key] = written[identity]
            row["parts"] = []
        else:
            written[identity] = key
            pending[key] = row
            row["parts"] = []
        result[key] = row
    return result, pending, aliases


def estimate(files: dict, parent: Snapshot | None = None, *, limits=None):
    from package import plan
    _validate_files(files)
    _, pending, _ = _resolve(files, parent)
    batch = plan(pending, limits=limits)
    return {"paths": len(files), "new_payloads": len(pending), "new_volumes": len(batch),
            "new_bytes": sum(row["size"] for row in pending.values()),
            "volume_upper_bound": sum(v["size_bound"] for v in batch)}


@contextmanager
def _writer(store: Path) -> Iterator[None]:
    store.mkdir(parents=True, exist_ok=True)
    lock = store / ".building"
    with lock.open("xb") as f:
        f.write(str(os.getpid()).encode("ascii"))
    try:
        yield
    finally:
        lock.unlink()


def _checksums(doc: dict, digest: str) -> bytes:
    hashes = {v["name"]: v["sha256"] for v in doc["volumes"] if v["release"] == doc["tag"]}
    hashes.update({name: ref["sha256"] for name, ref in doc["tables"].items()})
    hashes["manifest.json"] = digest
    return "".join(f"{hashes[name]}  {name}\n" for name in sorted(hashes)).encode("ascii")


def _finish(folder: Path, doc: dict, files: dict, items: list, changes: list):
    fmt = folder / "FORMAT.md"
    fmt.write_bytes(Path(__file__).with_name("FORMAT.md").read_bytes())
    tables = {"FORMAT.md": _descriptor(fmt)}
    for table, rows in (("files", files.values()), ("items", items), ("changes", changes)):
        if table == "changes" and doc["parent"] is None:
            continue
        filename = f"{table}.jsonl.gz"
        tables[filename] = _write_table(folder / filename, rows)
    doc["tables"] = tables
    (folder / "manifest.json").write_bytes(canonical(doc))
    digest = sha(folder / "manifest.json")
    (folder / "SHA256SUMS.txt").write_bytes(_checksums(doc, digest))
    entries = list(folder.iterdir())
    require(len(entries) <= MAX_ASSETS and all(f.stat().st_size <= MAX_VOLUME for f in entries),
            "资产数量或大小超出预算")
    return digest


def _register(store: Path, reg, doc, digest: str) -> None:
    entry = {k: doc[k] for k in ("tag", "base", "parent", "files", "items", "bytes")}
    entry.update(sha256=digest, manifest=f"{doc['tag']}/manifest.json")
    reg["versions"].append(entry)
    reg["latest"] = doc["tag"]
    folder = store / "catalog"
    folder.mkdir(exist_ok=True)
    data = canonical(reg)
    require(len(data) < 8 * 1024**2, "版本索引超过读取上限")
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        tmp = Path(f.name)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        tmp.replace(folder / "releases.json")
    finally:
        tmp.unlink(missing_ok=True)


def create(store: Path, tag: str, files: dict, items: list, sources: dict[str, Path],
           *, parent: Snapshot | None = None, limits=None, min_free: int = 0,
           coverage: dict | None = None, revision: str | None = None) -> Snapshot | None:
    """Write a full snapshot from a merged intake. Return None for an unchanged delta."""
    from package import pack
    from privacy import ensure_public

    tag_order(tag)
    store = direct(store)
    base = tag.startswith("archive-base-")
    require(base == (parent is None), "增量需要父快照，基线不能指定父快照")
    require(files or parent, "无可归档文件")
    require(revision is None or re.fullmatch(r"[0-9a-f]{40,64}", revision), "程序提交号不合法")
    _validate_files(files)
    items = sorted(items, key=item_key)
    validate_items(files, items)
    for key, row in files.items():
        ensure_public([key, row["language"]])
    for item in items:
        ensure_public(item)
    active, pending, aliases = _resolve(files, parent)
    changes = []
    if parent:
        changes.extend(_diff(parent.files, active, "file"))
        changes.extend(_diff({item_key(i): i for i in parent.items},
                             {item_key(i): i for i in items}, "item"))
    with _writer(store):
        reg = registry(store)
        versions = reg["versions"]
        if parent:
            require(reg["latest"] == parent.tag and versions[-1]["sha256"] == parent.digest,
                    "父版本已改变，须重新预览")
            if not changes:
                list(_dependencies(store, parent, active))
                return None
        require(not versions or tag_order(reg["latest"]) < tag_order(tag), "版本号必须递增")
        final = store / tag
        require(not final.exists() and not linklike(final), "版本路径已被占用")
        with tempfile.TemporaryDirectory(dir=store, prefix=".building-") as staging:
            temp = Path(staging)
            folder = temp / tag
            folder.mkdir()
            addresses, volumes = pack(pending, sources, folder, tag, limits=limits, min_free=min_free)
            for key, parts in addresses.items():
                active[key]["parts"] = parts
            for key, original in aliases.items():
                active[key]["parts"] = active[original]["parts"]
            if parent:
                volumes.extend(_dependencies(store, parent, active))
            doc = {
                "format": FORMAT, "tag": tag, "date": tag_order(tag)[0].isoformat(),
                "base": parent.manifest["base"] if parent else tag,
                "lineage": (parent.manifest["lineage"] if parent else []) + [tag],
                "parent": parent.tag if parent else None,
                "contract_sha256": CONTRACT, "revision": revision,
                "files": len(active), "items": len(items), "changes": len(changes),
                "bytes": sum(f["size"] for f in active.values()),
                "volumes": sorted(volumes, key=lambda v: (v["release"], v["name"])),
                "coverage": coverage or {},
            }
            ensure_public(doc)
            validate_layout(doc, active, items)
            digest = _finish(folder, doc, active, items, changes)
            # Read the files we actually wrote through the same offline reader before registration.
            load(temp, tag, digest=digest)
            require(registry(store) == reg, "本地版本索引发生变化")
            folder.rename(final)
            _register(store, reg, doc, digest)
    return Snapshot(doc, active, items, digest)


def freeze(store: Path, tag: str, files: dict, items: list, parts: dict, volumes: list,
           *, contract_sha256: str, revision: str | None, coverage: dict) -> Snapshot:
    """Freeze baseline controls only. The caller has verified the external volumes."""
    from privacy import ensure_public

    date = tag_order(tag)[0]
    require(tag.startswith("archive-base-"), "仅可冻结基线")
    require(files, "无可归档文件")
    require(revision is None or re.fullmatch(r"[0-9a-f]{40,64}", revision), "程序提交号不合法")
    store = direct(store)
    active, pending, aliases = _resolve(files, None)
    require(parts.keys() == pending.keys(), "分段键与基线去重结果不符")
    for key, row in active.items():
        require("parts" not in files[key], "输入文件已包含分段")
        row["parts"] = parts[aliases.get(key, key)]
        ensure_public(row)
    items = sorted(items, key=item_key)
    for item in items:
        ensure_public(item)
    doc = {
        "format": FORMAT, "tag": tag, "date": date.isoformat(),
        "base": tag, "lineage": [tag], "parent": None,
        "contract_sha256": contract_sha256, "revision": revision,
        "files": len(active), "items": len(items), "changes": 0,
        "bytes": sum(f["size"] for f in active.values()),
        "volumes": sorted(volumes, key=lambda v: (v["release"], v["name"])),
        "coverage": coverage or {},
    }
    ensure_public(doc)
    validate_layout(doc, active, items)
    with _writer(store):
        final = store / tag
        require(not final.exists() and not linklike(final), "版本路径已被占用")
        with tempfile.TemporaryDirectory(dir=store, prefix=".building-") as staging:
            temp = Path(staging)
            folder = temp / tag
            folder.mkdir()
            digest = _finish(folder, doc, active, items, [])
            snapshot = load(temp, tag, digest=digest)
            _verify(folder / "FORMAT.md", snapshot.manifest["tables"]["FORMAT.md"])
            require((folder / "SHA256SUMS.txt").read_bytes() == _checksums(snapshot.manifest, digest),
                    "控制附件校验和不符")
            folder.rename(final)
    return snapshot
