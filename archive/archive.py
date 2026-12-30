"""Local intake of biliyt originals. No connection, publication or scheduler."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from filing import NAMES, TARGETS
import library
import storage as fs


def parser():
    cli = argparse.ArgumentParser(description="未明子资料档案库 · 本地接收、核对和取回")
    commands = cli.add_subparsers(dest="cmd", required=True)
    for name, text in [("receive", "接收完成品"), ("status", "查看馆藏"),
                       ("verify", "核对数据库、文件和未登记项"), ("restore", "按原交付路径取回")]:
        sub = commands.add_parser(name, help=text)
        sub.add_argument("library", type=Path, help="独立馆藏根目录")
        if name != "status":
            sub.add_argument("--progress", action="store_true")
        if name in ("receive", "restore"):
            sub.add_argument("--link-media", action="store_true",
                             help="仅在同卷为音视频创建硬链接。共用原件字节，不能防止原地修改或磁盘损坏")
        if name == "receive":
            sub.add_argument("downloads", type=Path, help="只读的 downloads 根目录")
            sub.add_argument("--only", type=Path, help="只接收 UTF-8 JSON 数组中明确列出的交付键")
            sub.add_argument("--rehash", action="store_true", help="不使用未变化文件的快速判断")
        if name == "restore":
            sub.add_argument("output", type=Path, help="独立恢复根目录")
        if name in ("verify", "restore"):
            sub.add_argument("--platform", choices=sorted(TARGETS))
            sub.add_argument("--kind", choices=sorted(NAMES))
            sub.add_argument("--id", dest="code", help="作品标识，分 P 使用 --part")
            sub.add_argument("--part", help="例如 P2")
            sub.add_argument("--role", help="例如 subtitle 或 comment")
    return cli


def progress(n, total):
    print(n, f"/ {total}" if total is not None else "files", file=sys.stderr, flush=True)


def run(args):
    if args.cmd == "status":
        return library.summary(args.library)
    show = progress if args.progress else None
    if args.cmd == "receive":
        keys = None
        if args.only:
            keys = json.loads(fs.root_path(args.only).read_text(encoding="utf-8-sig"))
            fs.require(isinstance(keys, list) and all(isinstance(k, str) for k in keys)
                       and len(keys) == len(set(keys)), "交付清单必须是无重复文件键的数组")
        return library.receive(args.downloads, args.library, selected=keys, rehash=args.rehash,
                               link_media=args.link_media, progress=show)
    filters = {k: getattr(args, k) for k in ("platform", "kind", "code", "part", "role")}
    if args.cmd == "verify":
        return library.verify(args.library, progress=show, **filters)
    return library.restore(args.library, args.output, progress=show, link_media=args.link_media, **filters)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get("damaged") or result.get("unregistered") or result.get("warnings"):
            return 2
        return 0
    except (ValueError, OSError, sqlite3.Error, UnicodeError, OverflowError) as exc:
        print(f"操作停止。{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
