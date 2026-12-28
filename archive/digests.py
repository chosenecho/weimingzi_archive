"""Restartable local baseline computation. All receipts are private."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
import sys
import tempfile
import zlib

import ingest
import privacy
import relations
import manifest as m
import package
import rolling
from manifest import canonical, decode, direct, require

GIB = 1 << 30
LIMIT = 16 * GIB
RESERVE = 20 * GIB


def fingerprint(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def write(path, value):
    direct(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(canonical(value))
        out.flush()
        os.fsync(out.fileno())
    Path(out.name).replace(path)


def capacity(work, extra=0):
    used = 0
    for folder, dirs, files in os.walk(work):
        for name in dirs + files:
            p = Path(folder, name)
            require(not m.linklike(p), "工作区存在链接")
            used += ((p.stat().st_size + 4095) // 4096 + 1) * 4096
    require(used + extra <= LIMIT and shutil.disk_usage(work).free >= RESERVE + extra,
            "工作区超过 16 GiB 或盘上余量不足 20 GiB")
    return used


@contextmanager
def exclusive(work):
    """OS releases this lock even after a crash."""
    work.mkdir(parents=True, exist_ok=True)
    with direct(work / "owner.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def inventory(root):
    result = {}
    for key, reason in ingest._entries(root):
        require(not reason, "输入包含不受支持的目录或链接")
        result[key] = list(ingest._identity(root / key))
    return result


def pin(path, value):
    if path.exists():
        require(decode(direct(path).read_bytes()) == value, "冻结参数或来源变化，请另建工作区")
    else:
        write(path, value)


def _accept(stage, key):
    # Independent ledgers avoid sharing counters and preserve stable merge order.
    item = ingest.Intake(stage.root, stage.work)
    item.accept(key, True)
    return item


def _reviewed(stage, media):
    """Reuse screened media dispositions, never import old payloads or hashes."""
    for line in media.read_bytes().splitlines():
        entry = decode(line)
        key, old = entry["key"], entry["row"]
        platform, target, relative = m.split_key(key)
        role, language = relations.classify(key)
        decision, reasons = entry["disposition"]
        require(role in ("audio", "video") and role == old["role"]
                and key not in stage.files and key == m.file_key(old)
                and decision in ("original", "redacted")
                and old["redacted"] == (decision == "redacted")
                and (role == "video" or not old["redacted"]), "媒体处置记录无效")
        stage.files[key] = dict(platform=platform, target_id=target, path=relative,
            role=role, language=language or "", size=old["size"], sha256="",
            redacted=old["redacted"], parts=[])
        stage.sources[key] = stage.root / key
        stage.decision(key, decision, reasons)
        stage.scanned += 1
        stage.deferred += 1


def media_source(stage, key):
    source, row = stage.sources[key], stage.files[key]
    if row["role"] in ("video", "audio") and row["redacted"] and isinstance(source, Path):
        source = ingest.PublicMKV(source, tuple(privacy.mkv_edits(source)))
        stage.sources[key] = source
    return source


def prepare(root, work, tag, expected=None, jobs=4, media=None, media_digest=None):
    require(tag.startswith("archive-base-"), "只接受基线标签")
    m.tag_order(tag)
    m.disjoint(root, work)
    capacity(work, 2 * GIB)
    states = inventory(root)
    if expected is not None:
        require({k: v[2:4] for k, v in states.items()} == expected, "输入与审阅盘点不符")
    code = Path(__file__).parent
    identity = dict(tag=tag, contract=m.CONTRACT, root=str(root), states=states,
                    python=sys.version, zlib=zlib.ZLIB_RUNTIME_VERSION,
                    program={name: m.sha(code / name) for name in (
                        "package.py", "ingest.py", "privacy.py", "relations.py",
                        "rolling.py", "digests.py", "FORMAT.md")})
    pin(work / "input.json", identity)
    print("inventory", len(states), sum(v[2] for v in states.values()), flush=True)
    copies = direct(work / "copies")
    copies.mkdir(exist_ok=True)
    stage = ingest.Intake(root, copies)
    if media:
        require(expected is not None and m.sha(media) == media_digest, "缺少匹配的媒体审阅记录或盘点")
        _reviewed(stage, media)
        require(all(k in states and states[k][2] == r["size"] for k, r in stage.files.items()),
                "媒体长度或路径已变化")
    keys = sorted(states.keys() - stage.files.keys())
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for i in range(0, len(keys), 256):
            if i % 1024 == 0:
                capacity(work, 256 << 20)
            for item in pool.map(lambda k: _accept(stage, k), keys[i:i + 256]):
                stage.files.update(item.files)
                stage.sources.update(item.sources)
                stage.originals.update(item.originals)
                stage.decisions.update(item.decisions)
                stage.deferred += item.deferred
                stage.scanned += item.scanned
            print("intake", stage.scanned, flush=True)
    stage.associate()
    require(not stage.blocked and all(v[0] in ("original", "redacted", "temporary")
            for v in stage.decisions.values()), "接收存在待处理或排除项")
    require(not stage.report()["associations"]["unassociated_paths"], "文件未关联")
    require(states == inventory(root), "接收期间源变化")
    # Resolve same-length candidates before planning. An empty digest is never proof of equality.
    groups = {}
    for key, row in stage.files.items():
        if not row["sha256"]:
            groups.setdefault((row["role"], row["size"]), []).append(key)
    for keys in groups.values():
        if len(keys) > 1:
            for key in keys:
                source = media_source(stage, key)
                if isinstance(source, ingest.PublicMKV):
                    original, public = source.hashes()
                else:
                    original = public = m.sha(source)
                row = stage.files[key]
                row["sha256"] = public
                stage.originals[key] = dict(size=row["size"], sha256=original)
    _, unique, _ = m._resolve(stage.files, None)
    plan = rolling.batches(package.plan(unique))
    stamp = fingerprint([identity, stage.files, stage.items, stage.originals, plan])
    pin(work / "layout.json", dict(stamp=stamp, batches=[
        [v["name"] for v in batch] for batch in plan]))
    print("layout", len(plan), len(unique), sum(map(len, plan)), flush=True)
    return stage, states, plan, stamp


def compute(stage, states, work, tag, plan, stamp, jobs):
    folder = direct(work / "receipts")
    folder.mkdir(exist_ok=True)

    def one(number, batch):
        path = direct(folder / f"B{number:03}.json")
        keys = {e["key"] for v in batch for e in v["entries"]}
        missing = {k for k in keys if not stage.files[k]["sha256"]}
        marker = fingerprint([stamp, number, batch])
        if path.exists():
            record = decode(path.read_bytes())
            checksum = record.pop("checksum")
            require(record["marker"] == marker and fingerprint(record) == checksum,
                    "批次回执损坏或不属于本计划")
        else:
            rows = {k: dict(stage.files[k]) for k in keys}
            sources = {k: media_source(stage, k) for k in keys}
            for key in missing:
                if isinstance(sources[key], ingest.PublicMKV):
                    sources[key] = replace(sources[key], original=hashlib.sha256())
                require(list(ingest._identity(stage.root / key)) == states[key], "读取前媒体变化")
            parts, volumes = rolling.render(batch, tag, rows, sources, discover=True)
            media = {}
            for key in missing:
                public = rows[key]["sha256"]
                source = sources[key]
                raw = source.original.hexdigest() if isinstance(source, ingest.PublicMKV) else public
                media[key] = [raw, public]
                require(list(ingest._identity(stage.root / key)) == states[key], "读取后媒体变化")
            record = dict(marker=marker, media=media, parts=parts, volumes=volumes)
            write(path, dict(record, checksum=fingerprint(record)))
        require(set(record["parts"]) == keys and set(record["media"]) == missing,
                "批次文件集合不一致")
        return number, record

    parts, volumes = {}, []
    total = 0
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        tasks = [pool.submit(one, i, b) for i, b in enumerate(plan, 1)]
        try:
            for count, job in enumerate(as_completed(tasks), 1):
                number, record = job.result()
                for key, (raw, public) in record["media"].items():
                    row = stage.files[key]
                    row["sha256"] = public
                    stage.originals[key] = dict(size=row["size"], sha256=raw)
                    media_source(stage, key)
                parts.update(record["parts"])
                volumes.extend(record["volumes"])
                total += sum(x["size"] for x in record["volumes"])
                print("freeze", count, "/", len(plan), "batch", number, "bytes", total, flush=True)
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
    stage.deferred = sum(not f["sha256"] for f in stage.files.values())
    stage.ready()
    require(inventory(stage.root) == states, "冻结时输入已变化")
    require(len(stage.originals) == len(stage.files), "原件摘要缺失")
    require(set(m._resolve(stage.files, None)[1]) == set(parts), "去重结果发生变化")
    pin(work / "originals.json", stage.originals)
    capacity(work, 128 << 20)
    return parts, volumes
