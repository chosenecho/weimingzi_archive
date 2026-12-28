"""Local archive CLI. Explicit simulation commands use IPv4 loopback only."""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path

import catalog
import ingest
import manifest
import restore
from manifest import direct, disjoint, require


def _selection(parser):
    parser.add_argument("--all", dest="all_files", action="store_true", help="显式选择整个快照")
    for name in ("id", "platform", "target", "language", "path"):
        parser.add_argument("--" + name, action="append", default=[], dest=name + "s")
    parser.add_argument("--type", action="append", dest="roles", choices=sorted(manifest.ROLES), default=[])


def _parser():
    parser = argparse.ArgumentParser(description="未明子档案库 · 离线接收、分卷、恢复与检索")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, title in (("audit", "只读检查一次交付"), ("build", "在本地生成基线或增量")):
        p = commands.add_parser(name, help=title)
        p.add_argument("--downloads", type=Path, required=True)
        p.add_argument("--store", type=Path, required=name == "build")
        p.add_argument("--work", type=Path, help="隔离临时目录的父目录")
        p.add_argument("--include", type=Path, help="UTF-8 JSON 文件键数组，限定本批交付")
        p.add_argument("--withdraw", type=Path, help="UTF-8 JSON 文件键数组，显式撤回旧路径")
        p.add_argument("--parent", help="增量的父版本标签")
        p.add_argument("--report", type=Path, help="新建私有处置报告")
        if name == "build":
            p.add_argument("--tag", required=True)
            p.add_argument("--reserve-mib", type=int, default=1024)
        else:
            p.add_argument("--defer-media", action="store_true",
                           help="检查视频和外置音轨的元信息，推迟整文件摘要，不能封版")
    p = commands.add_parser("versions", help="查看本地版本登记")
    p.add_argument("--store", type=Path, required=True)
    for name, title in (("show", "查看清单"), ("list", "按条件列出文件"),
                        ("restore", "预览或恢复指定资料"), ("verify", "核验已恢复文件或全部卷"),
                        ("catalog", "生成 Markdown 目录"), ("index", "从已恢复文件建立检索库")):
        p = commands.add_parser(name, help=title)
        p.add_argument("--store", type=Path, required=True)
        p.add_argument("--tag", help="指定本地版本，省略时使用本地最近登记")
        p.add_argument("--digest", help="独立副本的可信清单 SHA-256，须同时指定版本")
        if name in ("list", "restore", "verify"):
            _selection(p)
        if name in ("restore", "verify", "catalog", "index"):
            p.add_argument("--output", type=Path, required=name != "verify")
        if name == "restore":
            p.add_argument("--plan", action="store_true", help="只预览，不写入输出")
            p.add_argument("--reserve-mib", type=int, default=1024)
        if name == "verify":
            p.add_argument("--volumes", action="store_true", help="校验当前快照引用的全部实体卷")
        if name == "index":
            p.add_argument("--db", type=Path, required=True)
    p = commands.add_parser("simulate-upload", help="向本机模拟器暂存并核对本地版本")
    p.add_argument("--port", required=True, type=int)
    p.add_argument("--store", type=Path, required=True)
    p.add_argument("--state", type=Path, required=True, help="独立的本机模拟登记目录")
    p.add_argument("--tag", required=True)
    p.add_argument("--revision", required=True, help="模拟发布计划固定的提交标识")
    p.add_argument("--promote", action="store_true", help="在本机模拟公开、匿名核验和登记")
    p = commands.add_parser("simulate-fetch", help="从本机模拟器匿名取回指定资料")
    p.add_argument("--port", required=True, type=int)
    p.add_argument("--tag", required=True)
    p.add_argument("--digest", required=True, help="独立保留的清单 SHA-256")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--plan", action="store_true")
    p.add_argument("--reserve-mib", type=int, default=1024)
    _selection(p)
    p = commands.add_parser("search", help="在本地检索库中查找字面词")
    p.add_argument("--db", type=Path, required=True)
    p.add_argument("--kind", action="append", default=[])
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("query")
    return parser


def _keys(path):
    if path is None:
        return None
    keys = manifest.decode(direct(path).read_text(encoding="utf-8-sig"))
    require(isinstance(keys, list) and all(isinstance(k, str) for k in keys)
            and len(keys) == len(set(keys)), "批次必须是无重复文件键的 JSON 数组")
    for key in keys:
        manifest.split_key(key)
    return keys


def _reserve(args):
    require(args.reserve_mib >= 0, "保留空间不能为负")
    return args.reserve_mib * 1024**2


def _receive(args):
    build = args.command == "build"
    root = direct(args.downloads)
    store = direct(args.store) if args.store else None
    parent = None
    if args.parent:
        require(store is not None, "增量审计需要指定存储根")
        parent = manifest.load(store, args.parent)
    if build:
        manifest.tag_order(args.tag)
        require(args.tag.startswith("archive-base-") == (parent is None), "请明确增量的父版本")
    keys, withdraw = _keys(args.include), _keys(args.withdraw) or []
    work = direct(args.work or Path(tempfile.gettempdir()))
    roots = [root] + ([store] if store else [])
    if args.report:
        report = direct(args.report)
        require(not report.exists(), "报告路径已被占用")
        roots.append(report)
    disjoint(*roots)
    require(not work.is_relative_to(root) and not (store and work.is_relative_to(store)),
            "临时目录不得放在输入或存储根内")
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work, prefix="archive-") as tmp:
        intake = ingest.collect(root, Path(tmp) / "batch", keys=keys, withdraw=withdraw,
                                defer_media=not build and args.defer_media, parent=parent, store=store)
        result = intake.report()
        for group in ("errors", "warnings"):
            result[group] = dict(Counter(issue["code"] for issue in result[group]))
        if args.report:
            report.parent.mkdir(parents=True, exist_ok=True)
            with report.open("xb") as out:
                out.write(manifest.canonical(intake.report(detail=True)))
        if result["errors"] or result["dispositions"].get("pending"):
            return dict(result, status="blocked")
        if not build and intake.deferred:
            return dict(result, status="inventory")
        intake.ready()
        plan = manifest.estimate(intake.files, parent)
        result["plan"] = plan
        if not build:
            return dict(result, status="checked")
        reserve = _reserve(args)
        ancestor = next(p for p in (store, *store.parents) if p.exists())
        require(shutil.disk_usage(ancestor).free >= plan["volume_upper_bound"] + reserve,
                "临时卷空间不足，未写入版本")
        snap = manifest.create(store, args.tag, intake.files, intake.items, intake.sources,
                               parent=parent, min_free=reserve, coverage=intake.coverage())
        if not snap:
            return dict(result, status="unchanged", tag=parent.tag)
        return dict(result, status="local", tag=snap.tag, sha256=snap.digest)


def _select(args, snap):
    filters = {name: getattr(args, name) for name in
               ("ids", "roles", "languages", "platforms", "targets", "paths")}
    require(not args.all_files or not any(filters.values()), "全选不能与筛选条件混用")
    keys = restore.select_files(snap.files, snap.items, **filters, all_files=args.all_files)
    require(keys, "没有选中文件，请检查条件或使用 --all")
    return keys


def _simulate(args):
    from loopback import Client
    client = Client(args.port)
    manifest.tag_order(args.tag)
    for field in ("store", "state", "output"):
        location = getattr(args, field, None)
        require(not location or not (location.drive.startswith("\\\\") or str(location).startswith("//")),
                "模拟演练只允许本地目录")
    if args.command == "simulate-upload":
        import publish
        disjoint(args.store, args.state)
        result = publish.rehearse(client, direct(args.store), args.tag, direct(args.state),
                                   args.revision, promote=args.promote)
        return dict(result, simulation=True, sent_bytes=client.sent, received_bytes=client.received)
    import download
    reserve = _reserve(args)
    output = direct(args.output)
    snap = download.snapshot(client, args.tag, args.digest)
    metadata = client.received
    keys = _select(args, snap)
    result = download.fetch(client, snap, keys, output, min_free=reserve, plan=args.plan)
    if args.plan:
        result["related_not_selected"] = restore.omitted_files(
            snap.files, snap.items, keys, ids=args.ids, platforms=args.platforms, targets=args.targets)
    return dict(result, simulation=True, tag=snap.tag, sha256=snap.digest,
                metadata_bytes=metadata, received_bytes=client.received)


def run(args):
    cmd = args.command
    if cmd in ("simulate-upload", "simulate-fetch"):
        return _simulate(args)
    if cmd in ("audit", "build"):
        return _receive(args)
    if cmd == "search":
        return catalog.search(direct(args.db), args.query, kinds=args.kind, limit=args.limit)
    store = direct(args.store)
    if cmd == "versions":
        return manifest.registry(store)
    require(not args.digest or args.tag, "脱离索引时须显式指定版本")
    snap = manifest.load(store, args.tag, digest=args.digest)
    if cmd == "show":
        return {"sha256": snap.digest, "manifest": snap.manifest}
    if cmd == "catalog":
        dest = direct(args.output)
        require(dest.parent == store and dest.name not in ("catalog", ".building"),
                "本地浏览目录须为存储根下的新目录，例如 browse")
        return catalog.render(dest, snap.tag, snap.files, snap.items)
    if cmd == "index":
        disjoint(store, args.output, args.db)
        return catalog.index(direct(args.db), direct(args.output) / "downloads", snap.tag, snap.files, snap.items)
    if cmd == "verify" and args.volumes:
        require(not any((args.ids, args.roles, args.languages, args.platforms, args.targets,
                         args.paths, args.all_files, args.output)),
                "整卷校验与文件选择请分开执行")
        return restore.verify_volumes(store, snap.volumes)
    keys = _select(args, snap)
    if cmd == "list":
        return {"tag": snap.tag, "matches": len(keys), "files": {k: snap.files[k] for k in keys}}
    require(args.output, "请指定恢复目标 --output")
    # Normalize the user's working directory once, never the keys in a manifest.
    output = direct(args.output)
    disjoint(store, output)
    if cmd == "verify":
        return restore.verify(snap.files, keys, output)
    if args.plan:
        reserve = _reserve(args)
        plan = restore.preview(store, snap.files, snap.volumes, keys, output)
        related = restore.omitted_files(snap.files, snap.items, keys, ids=args.ids,
                                        platforms=args.platforms, targets=args.targets)
        plan.update(tag=snap.tag, sha256=snap.digest, related_not_selected=related,
                    reserve_bytes=reserve,
                    space_sufficient=(plan["files"] == plan["reused_files"] or
                                      plan["free_bytes"] >= plan["required_bytes"] + reserve))
        return plan
    return restore.restore(store, snap.files, snap.volumes, keys, output, min_free=_reserve(args))


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        result = run(args)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 1 if result.get("status") == "blocked" or result.get("extra") else 0
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, EOFError,
            OverflowError, RecursionError) as exc:
        # Raw parser exceptions and filesystem paths may contain private material.
        if args.command == "simulate-fetch" and hasattr(exc, "ref") and hasattr(exc, "received"):
            detail = f"模拟下载中断，卷 {exc.ref}，文件 {exc.key}，本次已读 {exc.received} 字节。可用相同命令重试"
        elif args.command == "simulate-upload" and "已公开、未登记" in str(exc):
            detail = "本机模拟版本已公开、未登记。核对进度与附件后，用同一计划重试补登记"
        elif args.command.startswith("simulate-") and isinstance(exc, OSError):
            status = getattr(exc, "status", None)
            detail = f"本机模拟服务返回 HTTP {status}" if status else "本机传输或读写中断，请核对原计划后重试"
        elif isinstance(exc, ValueError) and not isinstance(exc, UnicodeError):
            detail = str(exc).splitlines()[0][:240] if str(exc) else "格式错误"
        elif isinstance(exc, OSError):
            detail = f"文件访问失败 ({exc.errno})，请检查路径、权限、同名文件和剩余空间"
        else:
            detail = "数据格式或本地索引异常"
        print("操作停止，" + detail, file=sys.stderr)
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
