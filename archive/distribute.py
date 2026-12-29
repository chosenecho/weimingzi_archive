"""Publish a verified local baseline in one GitHub Release, with resumable batches."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import tempfile
import time

import catalog
import digests as d
from github_release import GitHub
import ingest
import manifest as m
from manifest import direct, require
import package
import privacy
import public_release
import rolling

REPO = public_release.REPO


def release_warning():
    """Use the same notice as the standalone reader, with links valid on Releases."""
    intro = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
    warning = intro.split("\n\n", 2)[1]
    require(warning.startswith("> [!WARNING]\n") and "免责声明与二创警告" in warning
            and "](LICENSE)" in warning and "](CONTENT-RIGHTS.md)" in warning,
            "归档说明缺少版权与二创警告")
    prefix = f"https://github.com/{REPO}/blob/main/archive/"
    return (warning.replace("](LICENSE)", f"]({prefix}LICENSE)")
            .replace("](CONTENT-RIGHTS.md)", f"]({prefix}CONTENT-RIGHTS.md)"))


def read(path):
    return m.decode(direct(path).read_bytes())


def validated(work, digest):
    summary = read(work / "frozen.json")
    checked = read(work / "verified.json")
    tag = summary["tag"]
    m.tag_order(tag)
    require(tag.startswith("archive-base-") and summary["manifest"] == checked["manifest"] == digest,
            "需要全库回读记录和指定的基线摘要")
    store = direct(work / "control")
    snap = m.load(store, tag, digest=digest)
    require(snap.manifest["contract_sha256"] == m.CONTRACT and snap.manifest["revision"],
            "契约或提交号不符")
    _, unique, _ = m._resolve(snap.files, None)
    batches = rolling.batches(package.plan(unique))
    refs = {v["name"]: v for v in snap.volumes}
    require(len(batches) == checked["batches"] and len(refs) == checked["volumes"]
            and len(snap.files) == checked["files"] and checked["peak"] <= d.LIMIT,
            "本地验收计数或峰值错误")
    for i, batch in enumerate(batches, 1):
        name = f"B{i:03}"
        receipt = read(work / "checked" / (name + ".json"))
        result = dict(manifest=digest, batch=name, volumes=[refs[v["name"]] for v in batch])
        require(receipt["result"] == result and receipt["checksum"] == d.fingerprint(result),
                "本地批次验收不完整")
    folder = store / tag
    controls = ["files.jsonl.gz", "items.jsonl.gz", "FORMAT.md", "manifest.json", "SHA256SUMS.txt"]
    require({p.name for p in folder.iterdir()} == set(controls), "控制附件集合不符")
    require(direct(folder / controls[-1]).read_bytes() == m._checksums(snap.manifest, digest),
            "校验附件不符")
    for name in controls:
        path = direct(folder / name)
        ref = snap.manifest["tables"].get(name) or m._descriptor(path)
        m._verify(path, ref)
        refs[name] = dict(ref, name=name)
    require(sum(r["size"] for r in refs.values()) == summary["bytes"], "附件总量不一致")
    return snap, batches, refs, controls


class Transfer:
    def __init__(self, work, snap, refs):
        self.work, self.snap, self.refs = work, snap, refs
        self.api = GitHub(REPO)
        self.progress = work / "remote.json"
        self.state = dict(repository=REPO, tag=snap.tag, manifest=snap.digest,
                          revision=snap.manifest["revision"])
        if self.progress.exists():
            saved = read(self.progress)
            require(all(saved.get(k) == v for k, v in self.state.items()), "任务身份冲突")
            self.state = saved
        self.body = release_warning() + "\n\n" + (
            f"原始采集成果基线，共 {len(snap.files):,} 个公开文件，{len(snap.volumes)} 个数据卷。\n\n"
            "视频、音轨、字幕、弹幕、评论、图文和元数据共用一份完整快照。"
            "评论以采集时可见内容为准。已清除识别到的私有运行信息。\n\n"
            f"[查找与恢复](https://github.com/{REPO}/blob/main/archive/README.md) · "
            f"[内容权利说明](https://github.com/{REPO}/blob/main/archive/CONTENT-RIGHTS.md)\n\n"
            f"manifest.json SHA-256：{snap.digest}")
        self.rows = {}

    def bind(self):
        tag = self.snap.tag
        release = self.api.find(tag)
        if release is None:
            require("id" not in self.state, "已绑定的远端版本消失")
            d.write(self.progress, self.state)
            release = self.api.create(tag, self.state["revision"], "未明子资料档案库 · " + tag, self.body)
        require(release.get("target_commitish") == self.state["revision"]
                and release["tag_name"] == tag and not release.get("prerelease")
                and release["id"] == self.state.get("id", release["id"])
                and release.get("body", "").replace("\r\n", "\n") == self.body,
                "同名版本与计划不一致")
        self.rid = self.state["id"] = release["id"]
        self.draft = release["draft"]
        self.state.setdefault("verified", {})
        self.refresh()
        if not self.draft:
            require(self.rows.keys() == self.refs.keys(), "已公开版本缺件")

    def remember(self, asset):
        name = asset["name"]
        require(name in self.refs, "存在计划外附件")
        self.api.verify(asset, self.refs[name])
        saved = self.state["verified"]
        require(saved.get(name, asset["id"]) == asset["id"], "已验证附件身份变化")
        saved[name] = asset["id"]
        self.rows[name] = asset

    def refresh(self):
        self.rows = {}
        for asset in self.api.assets(self.rid):
            require(asset["name"] not in self.rows, "重复附件名")
            self.remember(asset)
        require(self.state["verified"].keys() <= self.rows.keys(), "已验证附件丢失")
        d.write(self.progress, self.state)

    def send(self, paths):
        """Only the owner writes receipts. Reconcile after all in-flight POSTs settle."""
        for attempt in range(7):
            missing = [p for p in paths if p.name not in self.rows]
            if not missing:
                return
            require(self.draft and all(p.name in self.refs for p in missing), "拒绝改写已发布版本")
            with ThreadPoolExecutor(max_workers=2) as pool:
                tasks = {pool.submit(self.api.upload, self.rid, p):p for p in missing}
                for job in as_completed(tasks):
                    path = tasks[job]
                    try:
                        self.remember(job.result())
                    except OSError as exc:
                        print("reconcile", path.name, str(exc), flush=True)
                        continue
                    d.write(self.progress, self.state)
                    print("uploaded", path.name, len(self.rows), "/", len(self.refs), flush=True)
            if all(p.name in self.rows for p in paths):
                return
            time.sleep(min(300, 15 * 2 ** attempt))
            self.refresh()
        require(all(p.name in self.rows for p in paths), "上传未完成，保留本批次")

    def finish(self):
        self.refresh()
        require(self.rows.keys() == self.refs.keys(), "远端缺件")
        current = self.api.get(self.rid)
        require(current["tag_name"] == self.snap.tag and
                current["target_commitish"] == self.state["revision"], "发布目标不符")
        if current["draft"]:
            require(self.draft, "发布状态改变")
            self.api.publish(self.rid, self.snap.tag)
        public = self.api.get(self.rid)
        require(not public["draft"] and not public["prerelease"] and
                public["tag_name"] == self.snap.tag, "公开状态异常")
        self.state["published"] = True
        d.write(self.progress, self.state)


def run(work, digest):
    snap, batches, refs, controls = validated(work, digest)
    source = read(work / "input.json")
    root = direct(Path(source["root"]))
    m.disjoint(root, work)
    require(d.inventory(root) == source["states"], "来源有变化")
    transfer = Transfer(work, snap, refs)
    transfer.bind()
    # Reuse the validated public copies by digest, including re-addressed images.
    copies = {}
    for path in direct(work / "copies").iterdir():
        copies[m.sha(direct(path))] = path
    pending = direct(work / "inflight.json")
    for i, batch in enumerate(batches, 1):
        saved = read(pending) if pending.exists() else None
        if all(v["name"] in transfer.rows for v in batch) and (not saved or saved["batch"] != i):
            continue
        if saved:
            require(saved["batch"] == i and saved["digest"] == digest, "待上传批次不符")
            dest = direct(work / saved["directory"])
            require(dest.parent == work and dest.name.startswith(f"upload-{i:03}-"),
                    "待上传目录错误")
            paths = [direct(dest / v["name"]) for v in batch]
            for p in paths:
                if p.exists() or p.name not in transfer.rows:
                    m._verify(p, refs[p.name])
            transfer.send(paths)
            for p in paths:
                p.unlink(missing_ok=True)
            if dest.exists():
                dest.rmdir()
            pending.unlink()
            continue
        sources = {}
        for key in {e["key"] for v in batch for e in v["entries"]}:
            row = snap.files[key]
            if not row["redacted"]:
                sources[key] = direct(root / key)
            elif row["role"] == "video":
                path = direct(root / key)
                sources[key] = ingest.PublicMKV(path, tuple(privacy.mkv_edits(path, replay=True)))
            else:
                sources[key] = copies[row["sha256"]]
        d.capacity(work, sum(v["size_bound"] for v in batch) + (128 << 20))
        dest = Path(tempfile.mkdtemp(prefix=f"upload-{i:03}-", dir=work))
        parts, volumes = rolling.render(batch, snap.tag, snap.files, sources, dest)
        require(volumes == [refs[v["name"]] for v in batch] and
                all(snap.files[k]["parts"] == p for k, p in parts.items()), "复建卷不符")
        d.write(pending, dict(batch=i, digest=digest, directory=dest.name))
        transfer.send([dest / v["name"] for v in volumes])
        require(all(v["name"] in transfer.rows for v in volumes), "当前批次未完成")
        for v in volumes:
            direct(dest / v["name"]).unlink()
        dest.rmdir()
        pending.unlink()
    for name in controls:
        transfer.send([direct(work / "control" / snap.tag / name)])
    require(d.inventory(root) == source["states"], "来源变化，停止正式公开")
    transfer.finish()
    d.capacity(work, 2 * d.GIB)
    result = public_release.smoke(REPO, snap.tag, digest, work)
    d.write(work / "anonymous.json", result)
    index = direct(work / "index")
    if not index.exists():
        stage = Path(tempfile.mkdtemp(prefix="index-", dir=work))
        catalog.render(stage / "browse", snap.tag, snap.files, snap.items, repo=REPO)
        m._register(stage, m.registry(stage), snap.manifest, digest)
        stage.rename(index)
    print("published", snap.tag, digest, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--publish", required=True, metavar="MANIFEST_SHA256")
    args = parser.parse_args()
    workspace = direct(args.work)
    with d.exclusive(workspace):
        run(workspace, args.publish)
