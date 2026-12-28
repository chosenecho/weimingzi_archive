"""Anonymous reader for published archive assets. No API, cookies or proxy settings."""

import argparse
import hashlib
import http.client
import json
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import download
import loopback
import manifest
from manifest import require


REPO = "chosenecho/weimingzi_archive"
_PREFIX = f"/{REPO}/releases/download/"
_CDN = {"release-assets.githubusercontent.com", "objects.githubusercontent.com",
        "github-releases.githubusercontent.com"}


def _redirect(location, original):
    require(location and location.isascii() and "\\" not in location and "#" not in location
            and all(32 < ord(c) < 127 for c in location), "非法下载跳转")
    url = urlsplit(location)
    require(url.scheme == "https" and url.path.startswith("/") and not url.path.startswith("//"),
            "只接受 HTTPS 附件跳转")
    # Compare the entire authority, excluding userinfo, ports and suffix lookalikes.
    if url.netloc == "github.com":
        require(url.path == original and not url.query, "跳转改变了仓库或附件")
    else:
        require(url.netloc in _CDN, "拒绝未知附件主机")
    return url.netloc, url.path + ("?" + url.query if url.query else "")


class _Body:
    def __init__(self, client, response):
        self.client = client
        self.response = response
        self.status = response.status
        self.getheader = response.getheader

    def read(self, amt=None):
        try:
            block = self.response.read(amt)
        except http.client.IncompleteRead as exc:
            self.client.received += len(exc.partial)
            raise OSError("公开附件下载中断") from None
        self.client.received += len(block)
        return block


class Client:
    def __init__(self, repo=REPO):
        require(repo == REPO, "仅支持 " + REPO)
        self.received = 0

    @contextmanager
    def open(self, path, start=None, length=None):
        tag, _, name = path.removeprefix(_PREFIX).partition("/")
        require(path == loopback.download_path(tag, name), "非法公开附件路径")
        headers = {"User-Agent": "weimingzi-archive-reader", "Accept-Encoding": "identity"}
        if start is not None or length is not None:
            require(type(start) is int and start >= 0 and type(length) is int and length > 0,
                    "非法下载区间")
            headers["Range"] = f"bytes={start}-{start + length - 1}"
        host, target = "github.com", path
        for _ in range(6):
            conn = http.client.HTTPSConnection(host, timeout=90)
            try:
                conn.request("GET", target, headers=headers)
                with conn.getresponse() as response:
                    if response.status in (301, 302, 303, 307, 308):
                        locations = response.headers.get_all("Location", [])
                        require(len(locations) == 1, "跳转缺少唯一地址")
                        host, target = _redirect(locations[0], path)
                        continue
                    if response.status not in (200, 206):
                        raise OSError(f"公开附件 {tag}/{name} HTTP {response.status}")
                    yield _Body(self, response)
                    return
            finally:
                conn.close()
        raise OSError("公开附件跳转次数超限")


def _controls(client, root, tag, digest):
    """Keep all control assets in a store readable by manifest.load without a catalog."""
    folder = root / tag
    folder.mkdir()
    limit = 32 * 1024**2
    with client.open(loopback.download_path(tag, "manifest.json")) as response:
        data = response.read(limit + 1)
        require(len(data) <= limit and not response.read(1), "清单过大")
        download._headers(response, len(data))
    require(hashlib.sha256(data).hexdigest() == digest, "清单摘要不符")
    doc = manifest.decode(data)
    require(doc["tag"] == tag, "清单版本不符")
    with (folder / "manifest.json").open("xb") as out:
        out.write(data)
    names = {"FORMAT.md", "files.jsonl.gz", "items.jsonl.gz"}
    if tag.startswith("archive-delta-"):
        names.add("changes.jsonl.gz")
    require(doc["tables"].keys() == names, "控制附件列表不符")
    for name in sorted(names):
        ref = doc["tables"][name]
        manifest._check_descriptor(ref)
        require(ref["size"] <= manifest.MAX_VOLUME, "控制附件过大")
        with client.open(loopback.download_path(tag, name)) as response:
            download._save(response, folder / name, ref["size"])
        if name not in ("files.jsonl.gz", "items.jsonl.gz"):
            manifest._verify(folder / name, ref)
    snap = manifest.load(root, tag, digest=digest)
    expected = manifest._checksums(snap.manifest, digest)
    sums = folder / "SHA256SUMS.txt"
    with client.open(loopback.download_path(tag, sums.name)) as response:
        download._save(response, sums, len(expected))
    require(sums.read_bytes() == expected, "公开校验和列表不符")
    return snap


def smoke(repo, tag, digest, work: Path) -> dict:
    """Verify one real music file in a fresh child of work. Retain evidence on disk."""
    client = Client(repo)
    manifest.tag_order(tag)
    download.restore._digest(digest)
    work = manifest.direct(work)
    work.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="public-smoke-", dir=work))
    snap = _controls(client, root, tag, digest)
    metadata = client.received
    candidates = [(row["size"], key) for key, row in snap.files.items()
                  if row["role"] == "music" and row["size"] > 0
                  and re.fullmatch(r"bilibili/bili_23191782/audio/(au[0-9]+)/\1\.\w+", key)]
    require(candidates, "快照没有非空的 B 站独立音乐")
    size, key = min(candidates)
    report = download.fetch(client, snap, [key], root)
    require(report["restored_files"] == 1, "未实际恢复独立音乐")
    path = manifest.direct(root / "downloads" / key)
    actual = manifest.sha(path)
    require(path.stat().st_size == size and actual == snap.files[key]["sha256"],
            "恢复后的独立音乐摘要或长度不符")
    return {"repo": repo, "tag": tag, "manifest_sha256": digest, "anonymous": True,
            "directory": root.name, "file": key, "size": size, "sha256": actual,
            "metadata_bytes": metadata, "received_bytes": client.received,
            "controls": sorted(p.name for p in (root / tag).iterdir()), "download": report}


def main():
    parser = argparse.ArgumentParser(description="匿名下载 " + REPO + " 的公开归档")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--digest", required=True, help="可信版本索引中的 manifest.json SHA-256")
    parser.add_argument("--output", type=Path, required=True, help="文件恢复到此目录下的 downloads/")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--all", action="store_true", help="恢复完整公开快照")
    choice.add_argument("--file", "--path", action="append", help="完整文件键，可重复")
    choice.add_argument("--object", "--id", action="append", help="对象 ID，含关联子对象，可重复")
    parser.add_argument("--role", action="append", choices=sorted(manifest.ROLES), help="限定文件类型，可重复")
    parser.add_argument("--platform", choices=sorted(manifest.TARGETS))
    parser.add_argument("--plan", action="store_true", help="只下载清单和索引，预估空间与传输量")
    args = parser.parse_args()
    try:
        output = manifest.direct(args.output)
        client = Client()
        snap = download.snapshot(client, args.tag, args.digest)
        metadata = client.received
        if args.file:
            require(set(args.file) <= snap.files.keys(), "有文件键不在快照中")
        elif args.object:
            for ident in set(args.object):
                matches = [i for i in snap.items if i["id"] == ident
                           and (not args.platform or i["platform"] == args.platform)]
                require(len(matches) == 1, f"对象不存在或不唯一，请限定平台或指定文件键：{ident}")
        keys = download.restore.select_files(
            snap.files, snap.items, paths=args.file or (), ids=args.object or (),
            roles=args.role or (), platforms=args.platform or (), all_files=args.all)
        require(keys, "没有符合条件的文件")
        report = download.fetch(client, snap, keys, output, plan=args.plan)
        report.update(tag=snap.tag, manifest_sha256=snap.digest, metadata_bytes=metadata,
                      received_bytes=client.received)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except (OSError, ValueError, http.client.HTTPException, KeyError, TypeError) as exc:
        parser.error(str(exc) if isinstance(exc, (OSError, ValueError)) else "响应或清单格式异常")


if __name__ == "__main__":
    main()
