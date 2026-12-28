"""Rehearse a pinned local snapshot against the loopback release simulator only."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
import re
import tempfile
from pathlib import Path

import download
import loopback
import manifest
import restore
from manifest import direct, require
from privacy import ensure_public

_API = "/repos/chosenecho/weimingzi_archive"
_RELEASES = _API + "/releases"


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(manifest.canonical(data))
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _assets(store, snap):
    """Only M1 output is eligible. Derive the checksum list independently."""
    doc = snap.manifest
    tables = doc["tables"]
    names = {"FORMAT.md", "files.jsonl.gz", "items.jsonl.gz"}
    if doc["parent"]:
        names.add("changes.jsonl.gz")
    require(tables.keys() == names, "版本附表不完整或多余")
    ensure_public(doc)
    for key, row in snap.files.items():
        ensure_public([key, row["language"]])
    for item in snap.items:
        ensure_public(item)

    folder = store / snap.tag
    refs = {v["name"]: v for v in snap.volumes if v["release"] == snap.tag}
    refs.update(tables)
    refs["manifest.json"] = dict(size=(folder / "manifest.json").stat().st_size, sha256=snap.digest)
    sums = "".join(f"{refs[n]['sha256']}  {n}\n" for n in sorted(refs)).encode("ascii")
    refs["SHA256SUMS.txt"] = dict(size=len(sums), sha256=hashlib.sha256(sums).hexdigest())
    require({p.name for p in folder.iterdir()} == refs.keys(), "本地发布附件缺失或多余")
    for name, ref in refs.items():
        require(ref["size"] <= manifest.MAX_VOLUME, "附件超出大小预算")
        manifest._verify(direct(folder / name), ref)
    return refs


def _plan(entry, revision, versions):
    # The manifest digest pins every volume, the exact file ranges and segment hashes.
    parent = entry["parent"]
    payload = dict(tag=entry["tag"], revision=revision, sha256=entry["sha256"],
                   parent=parent, parent_sha256=versions[parent]["sha256"] if parent else None)
    return hashlib.sha256(manifest.canonical(payload)).hexdigest()


def _pages(client, path, key):
    rows, ids = {}, set()
    page = 1
    while True:
        batch = client.json("GET", f"{path}?page={page}&per_page=30")
        require(isinstance(batch, list), "模拟服务分页响应异常")
        if not batch:
            return rows
        for row in batch:
            ident, name = row["id"], row[key]
            require(type(ident) is int and ident > 0 and ident not in ids and name not in rows,
                    "模拟服务返回重复或非法标识")
            rows[name] = row
            ids.add(ident)
        page += 1


def _ref(client, tag):
    try:
        sha = client.json("GET", f"{_API}/git/ref/tags/{tag}")["object"]["sha"]
    except loopback.StatusError as error:
        if error.status != 404:
            raise
        return None
    require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha), "标签提交号异常")
    return sha


def _check_release(client, release, tag, revision, plan, known_id=None):
    require(release["tag_name"] == tag and release["target_commitish"] == revision
            and release["body"] == plan and type(release["draft"]) is bool
            and type(release["id"]) is int and release["id"] > 0
            and (known_id is None or release["id"] == known_id),
            f"同名草稿或发布与计划冲突 {tag}")
    require(_ref(client, tag) == (None if release["draft"] else revision),
            f"标签与发布状态或提交不符 {tag}")


def _stream(client, path, ref):
    h = hashlib.sha256()
    remaining = ref["size"]
    with client.open(path) as resp:
        require(resp.status == 200 and not resp.getheader("Content-Range")
                and resp.getheader("Content-Length") == str(remaining), "整件回读长度或状态异常")
        while remaining:
            block = resp.read(min(1024**2, remaining))
            if not block:
                raise OSError("附件回读中断")
            remaining -= len(block)
            h.update(block)
        require(not resp.read(1) and h.hexdigest() == ref["sha256"], f"附件回读摘要不符 {path}")


def _check_asset(client, name, asset, ref, readbacks):
    require(asset["name"] == name and asset["state"] == "uploaded"
            and type(asset["size"]) is int and asset["size"] == ref["size"]
            and type(asset["id"]) is int and asset["id"] > 0, f"附件状态、名称或长度异常 {name}")
    if asset.get("digest") is None:
        key = (asset["id"], name, ref["size"], ref["sha256"])
        if key not in readbacks:
            _stream(client, f"{_RELEASES}/assets/{asset['id']}", ref)
            readbacks.add(key)
    else:
        require(asset["digest"] == "sha256:" + ref["sha256"], f"同名附件摘要不符 {name}")


def _inventory(client, rid, refs, readbacks, *, partial=False):
    rows = _pages(client, f"{_RELEASES}/{rid}/assets", "name")
    require(rows.keys() <= refs.keys(), "发布存在计划外附件")
    require(partial or rows.keys() == refs.keys(), "发布缺少计划附件")
    for name, asset in rows.items():
        _check_asset(client, name, asset, refs[name], readbacks)
    return {name: asset["id"] for name, asset in rows.items()}


def _dependencies(client, releases, snap, versions, readbacks, *, anonymous=False):
    parent = snap.manifest["parent"]
    if parent is None:
        return
    needed = {parent: []}
    for volume in snap.volumes:
        if volume["release"] != snap.tag:
            needed.setdefault(volume["release"], []).append(volume)
    for tag, volumes in needed.items():
        release = releases.get(tag)
        require(release and release["draft"] is False, f"依赖版本尚未公开 {tag}")
        revision = release["target_commitish"]
        entry = versions[tag]
        _check_release(client, release, tag, revision, _plan(entry, revision, versions))
        rows = _pages(client, f"{_RELEASES}/{release['id']}/assets", "name")
        require("manifest.json" in rows, f"缺少依赖清单 {tag}")
        meta = rows["manifest.json"]
        require(0 < meta["size"] <= 32 * 1024**2, "依赖清单长度异常")
        _check_asset(client, "manifest.json", meta,
                     dict(size=meta["size"], sha256=entry["sha256"]), readbacks)
        if anonymous:
            source = download.snapshot(client, tag, entry["sha256"])
            require(source.manifest["revision"] in (None, revision), "依赖版本提交号不符")
            declared = {v["name"]: v for v in source.volumes if v["release"] == tag}
        for v in volumes:
            name = v["name"]
            require(name in rows, f"缺少引用卷 {tag}/{name}")
            _check_asset(client, name, rows[name], v, readbacks)
            if anonymous:
                require(declared.get(name) == v, f"引用卷与来源清单不符 {tag}/{name}")


def _anonymous(client, snap, refs):
    remote = download.snapshot(client, snap.tag, snap.digest)
    for name in ("FORMAT.md", "changes.jsonl.gz", "SHA256SUMS.txt"):
        if name in refs:
            _stream(client, loopback.download_path(snap.tag, name), refs[name])
    sample = min(remote.files, key=lambda k: (not remote.files[k]["size"], remote.files[k]["size"], k))
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp)
        report = download.fetch(client, remote, [sample], output)
        require(report["restored_files"] == 1, "匿名抽样恢复未完成")
        # A gzip fetch or a 200 fallback already checked the entire volume.
        verified = set(report["verified_volumes"])
        for v in remote.volumes:
            if f"{v['release']}/{v['name']}" not in verified:
                _stream(client, loopback.download_path(v["release"], v["name"]), v)
        restore.verify(remote.files, [sample], output)


def _register(state, catalog, snap):
    require(manifest.registry(state) == catalog, "推荐索引已改变")
    updated = dict(catalog, versions=catalog["versions"].copy())
    manifest._register(state, updated, snap.manifest, snap.digest)


@contextmanager
def _writer(state):
    """An OS lock is released even if the uploader is killed during a request."""
    state.mkdir(parents=True, exist_ok=True)
    path = direct(state / ".simulation.lock")
    with path.open("a+b") as lock:
        require(os.fstat(lock.fileno()).st_nlink == 1, "模拟维护锁存在硬链接")
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("无法独占模拟维护目录，请核对是否已有写入者") from exc
        yield


def rehearse(client: loopback.Client, store: Path, tag: str, state: Path, revision: str,
             *, promote=False) -> dict:
    """Resume one simulated release. Only explicit promotion can change the catalog."""
    require(type(client) is loopback.Client, "仅支持本机模拟服务")
    require(type(promote) is bool and isinstance(revision, str)
            and re.fullmatch(r"[0-9a-fA-F]{40}", revision), "需要明确的发布参数和 40 位提交号")
    revision = revision.lower()
    manifest.tag_order(tag)
    require(not any(p.drive.startswith("\\\\") for p in (store, state)), "只允许本地目录")
    store, state = direct(store), direct(state)
    manifest.disjoint(store, state)
    with _writer(state):
        return _resume(client, store, tag, state, revision, promote)


def _resume(client, store, tag, state, revision, promote):
    snap = manifest.load(store, tag)
    require(snap.tag == tag and snap.manifest["revision"] in (None, revision), "本地版本或程序提交不符")
    require(not promote or snap.files, "没有可供匿名恢复验证的文件")
    local = manifest.registry(store)
    versions = {v["tag"]: v for v in local["versions"]}
    require(versions[tag]["sha256"] == snap.digest, "本地版本已改变")
    catalog = manifest.registry(state)
    known = {v["tag"]: v for v in catalog["versions"]}
    registered = tag in known
    if not registered:
        latest = catalog["latest"]
        require(not latest or manifest.tag_order(latest) < manifest.tag_order(tag), "推荐版本已改变")
        require(not snap.manifest["parent"] or latest == snap.manifest["parent"], "父版本未登记或已改变")
    for ancestor in snap.manifest["lineage"]:
        if ancestor != tag or registered:
            require(known.get(ancestor) == versions[ancestor], f"已登记版本与本地版本不符 {ancestor}")

    refs = _assets(store, snap)
    plan = _plan(versions[tag], revision, versions)
    path = direct(state / "progress" / f"{tag}.json")
    progress = dict(tag=tag, plan=plan, revision=revision, parent=snap.manifest["parent"],
                    sha256=snap.digest, files_sha256=refs["files.jsonl.gz"]["sha256"],
                    release_id=None, phase="planned", assets={})
    if path.exists():
        saved = manifest.decode(path.read_bytes())
        require(saved["plan"] == plan and saved["tag"] == tag, "与原发布计划冲突")
        progress.update(release_id=saved["release_id"], phase=saved["phase"], assets=saved["assets"])

    sent, received = client.sent, client.received
    uploaded = reused = 0
    readbacks = set()

    def checkpoint(phase):
        progress["phase"] = phase
        _save(path, progress)

    def report():
        return dict(tag=tag, release_id=progress["release_id"], phase=progress["phase"], plan=plan,
                    uploaded=uploaded, reused=reused, sent=client.sent - sent,
                    received=client.received - received)

    def unchanged():
        require(manifest.registry(state) == catalog and manifest.registry(store) == local,
                "推荐版本或本地版本发生变化")

    releases = _pages(client, _RELEASES, "tag_name")
    release = releases.get(tag)
    rid = progress["release_id"]
    was_public = registered or progress["phase"] in ("published_unregistered", "registered")
    if release is None:
        require(rid is None and not was_public and _ref(client, tag) is None, "发布丢失或同名标签已存在")
        _dependencies(client, releases, snap, versions, readbacks)
        checkpoint("planned")
        release = client.json("POST", _RELEASES, dict(tag_name=tag, target_commitish=revision,
                                                      draft=True, body=plan))
        require(release["draft"] is True, "创建草稿返回异常")
    _check_release(client, release, tag, revision, plan, rid)
    rid = progress["release_id"] = release["id"]
    endpoint = f"{_RELEASES}/{rid}"
    started_as_draft = release["draft"]
    if started_as_draft:
        require(not was_public, "已公开的发布退回草稿状态")
        if tag in releases:
            _dependencies(client, releases, snap, versions, readbacks)
        existing = _inventory(client, rid, refs, readbacks, partial=True)
        require(tag not in releases or path.exists() or existing, "缺少可证明原计划的草稿附件或进度")
        reused = len(existing)
        assets = progress["assets"] = {
            name: dict(id=ident, size=refs[name]["size"], sha256=refs[name]["sha256"], verified=True)
            for name, ident in existing.items()
        }
        checkpoint("uploading")
        for name, ref in refs.items():
            if name in existing:
                continue
            asset = client.upload(rid, name, store / tag / name)
            _check_asset(client, name, asset, ref, readbacks)
            uploaded += 1
            assets[name] = dict(id=asset["id"], size=ref["size"], sha256=ref["sha256"], verified=True)
            checkpoint("uploading")
        actual = _inventory(client, rid, refs, readbacks)
        require(actual == {n: a["id"] for n, a in assets.items()}, "附件标识已改变")
        checkpoint("draft")
        if not promote:
            return report()

        releases = _pages(client, _RELEASES, "tag_name")
        require(tag in releases and releases[tag]["draft"] is True, "待公开草稿已改变")
        _check_release(client, releases[tag], tag, revision, plan, rid)
        _dependencies(client, releases, snap, versions, readbacks, anonymous=True)
        require(_inventory(client, rid, refs, readbacks) == actual, "草稿附件发生变化")
        unchanged()
        release = client.json("PATCH", endpoint, {"draft": False})
        require(release["draft"] is False, "模拟发布未确认公开")
    else:
        reused = len(refs)

    # From this point no path may create a release, upload an asset, or patch a tag.
    try:
        checkpoint("registered" if registered else "published_unregistered")
        _check_release(client, release, tag, revision, plan, rid)
        actual = _inventory(client, rid, refs, readbacks)
        progress["assets"] = {name: dict(id=ident, size=refs[name]["size"],
                                         sha256=refs[name]["sha256"], verified=True)
                              for name, ident in actual.items()}
        if promote:
            if not started_as_draft:
                _dependencies(client, releases, snap, versions, readbacks, anonymous=True)
            _anonymous(client, snap, refs)
            if not registered:
                unchanged()
                _register(state, catalog, snap)
                registered = True
        checkpoint("registered" if registered else "published_unregistered")
    except Exception as error:
        if registered:
            raise
        raise OSError(f"{tag} 已公开、未登记，核验或登记失败：{error}") from error
    return report()
