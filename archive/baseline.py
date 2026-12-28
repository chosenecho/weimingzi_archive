"""Freeze a local full snapshot and optionally verify batches on disk. No network."""
import argparse
import re
from pathlib import Path
import shutil
import tempfile

import digests as d
import manifest as m
import rolling
from manifest import direct, require


def check_disk(stage, states, plan, work, snapshot, keep=None):
    """Only discard temporary verification output created by this invocation."""
    checked = direct(work / "checked")
    checked.mkdir(exist_ok=True)
    volumes = {v["name"]: v for v in snapshot.volumes}
    peak = d.capacity(work)
    for i, batch in enumerate(plan, 1):
        if keep is not None and i != keep:
            continue
        name = f"B{i:03}"
        path = direct(checked / (name + ".json"))
        expected = [volumes[v["name"]] for v in batch]
        receipt = dict(manifest=snapshot.digest, batch=name, volumes=expected)
        if keep is None and path.exists():
            saved = m.decode(path.read_bytes())
            require(saved["result"] == receipt and saved["checksum"] == d.fingerprint(saved["result"]),
                    "回读记录不匹配")
            peak = max(peak, saved["peak"])
            continue
        bound = sum(v["size_bound"] for v in batch)
        d.capacity(work, bound + (128 << 20))
        if keep is None:
            output = Path(tempfile.mkdtemp(prefix=name + "-", dir=work))
        else:
            output = direct(work / name)
            output.mkdir()
        parts, written = rolling.render(batch, snapshot.tag, stage.files, stage.sources, output)
        require(written == expected and all(snapshot.files[k]["parts"] == p for k, p in parts.items()),
                "写卷结果与冻结清单不符")
        peak = max(peak, d.capacity(work))
        require({p.name for p in output.iterdir()} == {v["name"] for v in expected}, "出现额外文件")
        if keep is None:
            d.write(path, dict(result=receipt, checksum=d.fingerprint(receipt), peak=peak))
            for row in written:
                direct(output / row["name"]).unlink()
            output.rmdir()
        print("readback", name, "peak", peak, flush=True)
    require(d.inventory(stage.root) == states, "回读期间源变化")
    if keep is None:
        d.write(work / "verified.json", dict(manifest=snapshot.digest, batches=len(plan),
                files=len(snapshot.files), volumes=len(volumes), peak=peak,
                packed_bytes=sum(v["size"] for v in volumes.values())))


def run(args):
    root, work = direct(args.downloads), direct(args.work)
    m.disjoint(root, work)
    m.tag_order(args.tag)
    require(re.fullmatch(r"[0-9a-f]{40,64}", args.revision), "需要完整的程序提交号")
    require(1 <= args.jobs <= 8, "并发范围 1 到 8")
    expected = m.decode(args.inventory.read_bytes()) if args.inventory else None
    with d.exclusive(work):
        if not (work / "input.json").exists():
            require(shutil.disk_usage(work).free >= d.LIMIT + d.RESERVE, "启动时需要至少 36 GiB 可用空间")
            require({p.name for p in work.iterdir()} == {"owner.lock"}, "请使用空工作目录")
        stage, states, plan, stamp = d.prepare(root, work, args.tag, expected, args.jobs,
                                               args.reviewed_media, args.review_sha256)
        if args.keep is not None:
            require(1 <= args.keep <= len(plan), "批次越界")
        d.pin(work / "revision.json", dict(revision=args.revision, stamp=stamp))
        parts, volumes = d.compute(stage, states, work, args.tag, plan, stamp, args.jobs)
        store = direct(work / "control")
        files = {k: {field: value for field, value in row.items() if field != "parts"}
                 for k, row in stage.files.items()}
        folder = direct(store / args.tag)
        anchor = direct(work / "frozen.json")
        if folder.exists():
            # Even a crash between the atomic promotion and receipt write is recoverable.
            digest = m.sha(direct(folder / "manifest.json"))
            snapshot = m.load(store, args.tag, digest=digest)
            active, _, aliases = m._resolve(files, None)
            for k, row in active.items():
                row["parts"] = parts[aliases.get(k, k)]
            require(snapshot.files == active and snapshot.items == sorted(stage.items, key=m.item_key)
                    and snapshot.volumes == sorted(volumes, key=lambda v: v["name"])
                    and snapshot.manifest["contract_sha256"] == m.CONTRACT
                    and snapshot.manifest["revision"] == args.revision
                    and snapshot.manifest["coverage"] == stage.coverage(), "已存快照与本轮输入不一致")
        else:
            snapshot = m.freeze(store, args.tag, files, stage.items, parts, volumes,
                                contract_sha256=m.CONTRACT, revision=args.revision, coverage=stage.coverage())
        require({p.name for p in folder.iterdir()} == set(snapshot.manifest["tables"]) |
                {"SHA256SUMS.txt", "manifest.json"}, "控制附件集合异常")
        require((folder / "SHA256SUMS.txt").read_bytes() == m._checksums(snapshot.manifest, snapshot.digest)
                and m.sha(folder / "FORMAT.md") == m.sha(Path(__file__).with_name("FORMAT.md")),
                "控制附件已变化")
        size = sum(p.stat().st_size for p in folder.iterdir())
        require(size <= 64 << 20, "控制附件超过预算")
        summary = dict(tag=args.tag, manifest=snapshot.digest, stamp=stamp,
                       files=len(files), items=len(stage.items), volumes=len(volumes),
                       batches=len(plan), bytes=sum(v["size"] for v in volumes) + size,
                       controls=size, max_volume=max(v["size"] for v in volumes))
        d.pin(anchor, summary)
        print("frozen", summary, flush=True)
        if args.verify or args.keep is not None:
            check_disk(stage, states, plan, work, snapshot, args.keep)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("downloads", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("tag")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--inventory", type=Path, help="expected map of relative paths to [size, mtime_ns]")
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--reviewed-media", type=Path, help="trusted local media disposition ledger")
    parser.add_argument("--review-sha256", help="pinned SHA-256 of the reviewed ledger")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true", help="write, read back and discard verification scratch")
    mode.add_argument("--keep", type=int, help="materialize a single numbered batch and retain it")
    run(parser.parse_args())
