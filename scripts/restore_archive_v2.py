#!/usr/bin/env python3
"""Download, verify, and restore the current archive-v2 release chain."""

from __future__ import annotations

import argparse
from hashlib import sha256
import http.client
import json
from pathlib import Path
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

try:
    from .archive_v2.publish import INDEX_PATH, load_index, validate_index
    from .archive_v2.release import (
        CHECKSUM_FILE,
        RELEASE_MANIFEST,
        restore_release_chain,
        verify_release,
    )
    from .archive_v2.store import ArchiveV2Error
except ImportError:  # Running this file directly from scripts/.
    from archive_v2.publish import INDEX_PATH, load_index, validate_index
    from archive_v2.release import (
        CHECKSUM_FILE,
        RELEASE_MANIFEST,
        restore_release_chain,
        verify_release,
    )
    from archive_v2.store import ArchiveV2Error


DEFAULT_REPO = "chosenecho/weimingzi_archive"
USER_AGENT = "weimingzi_archive-restore-v2/1.0"


def _open(url: str, headers: dict[str, str] | None = None):
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    failures = (urllib.error.URLError, TimeoutError, ConnectionError)
    for attempt in range(5):
        try:
            return urllib.request.urlopen(request, timeout=120)
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == 4:
                raise
        except failures:
            if attempt == 4:
                raise
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def _fetch_json(url: str) -> dict[str, Any]:
    for attempt in range(5):
        try:
            with _open(url) as response:
                value = json.load(response)
            break
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
            json.JSONDecodeError,
        ):
            if attempt == 4:
                raise
            time.sleep(2**attempt)
    if not isinstance(value, dict):
        raise ArchiveV2Error("Expected a JSON object from release index")
    return value


def _digest(path: Path) -> str:
    value = sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            value.update(block)
    return value.hexdigest()


def _download(url: str, destination: Path, expected: str) -> None:
    if destination.is_file() and _digest(destination) == expected:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    for attempt in range(5):
        offset = partial.stat().st_size if partial.is_file() else 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        try:
            response = _open(url, headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and partial.is_file():
                if _digest(partial) == expected:
                    partial.replace(destination)
                    return
                partial.unlink()
                continue
            if exc.code >= 500 and attempt < 4:
                time.sleep(2**attempt)
                continue
            raise
        try:
            with response:
                mode = "ab" if response.status == 206 and partial.is_file() else "wb"
                with partial.open(mode) as handle:
                    while block := response.read(1024 * 1024):
                        handle.write(block)
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
            OSError,
        ):
            if attempt == 4:
                raise
            time.sleep(2**attempt)
            continue
        if _digest(partial) == expected:
            partial.replace(destination)
            return
        if attempt < 4:
            partial.unlink(missing_ok=True)
            time.sleep(2**attempt)
            continue
        if _digest(partial) != expected:
            partial.unlink(missing_ok=True)
            raise ArchiveV2Error(
                f"Downloaded file failed SHA-256 verification: {destination.name}"
            )
    raise ArchiveV2Error(f"Could not download: {destination.name}")


def _download_bytes(url: str, expected: str) -> bytes:
    for attempt in range(5):
        try:
            with _open(url) as response:
                raw = response.read()
            break
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
        ):
            if attempt == 4:
                raise
            time.sleep(2**attempt)
    if sha256(raw).hexdigest() != expected:
        raise ArchiveV2Error("Release index manifest digest mismatch")
    return raw


def _release_url(repository: str, tag: str, name: str) -> str:
    return (
        f"https://github.com/{repository}/releases/download/{tag}/"
        + urllib.parse.quote(name, safe="")
    )


def _download_release(
    repository: str,
    record: dict[str, Any],
    cache: Path,
) -> Path:
    tag = record["tag"]
    folder = cache / tag
    folder.mkdir(parents=True, exist_ok=True)
    manifest_path = folder / RELEASE_MANIFEST
    manifest_raw = _download_bytes(
        _release_url(repository, tag, RELEASE_MANIFEST),
        record["manifest_sha256"],
    )
    if manifest_path.is_file() and manifest_path.read_bytes() != manifest_raw:
        raise ArchiveV2Error(f"Cached release manifest differs: {tag}")
    manifest_path.write_bytes(manifest_raw)
    manifest = json.loads(manifest_raw)
    # SHA256SUMS pins the manifest and every payload. The manifest digest is
    # already pinned by the Git index, so the complete package can be verified
    # again locally after this small control file and the payloads arrive.
    with _open(_release_url(repository, tag, CHECKSUM_FILE)) as response:
        checksum_raw = response.read()
    checksum_path = folder / CHECKSUM_FILE
    if checksum_path.is_file() and checksum_path.read_bytes() != checksum_raw:
        raise ArchiveV2Error(f"Cached release checksums differ: {tag}")
    checksum_path.write_bytes(checksum_raw)
    for asset in manifest["assets"]:
        _download(
            _release_url(repository, tag, asset["name"]),
            folder / asset["name"],
            asset["sha256"],
        )
    verify_release(folder)
    return folder


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--index", type=Path, help="Read the release index from a local file")
    parser.add_argument("--dest", type=Path, default=Path.cwd() / "data" / "archive-v2")
    parser.add_argument("--cache-dir", type=Path, default=Path.cwd() / ".cache" / "archive-v2")
    parser.add_argument("--tag", default="latest")
    parser.add_argument("--list", action="store_true", help="Print the indexed chain without downloading")
    parser.add_argument(
        "--release-dir",
        type=Path,
        action="append",
        help="Restore from local release directories instead of GitHub",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.release_dir:
            directories = [path.resolve() for path in args.release_dir]
            for directory in directories:
                verify_release(directory)
        else:
            if args.index:
                index = load_index(args.index, args.repo)
            else:
                index = validate_index(
                    _fetch_json(
                        f"https://raw.githubusercontent.com/{args.repo}/main/{INDEX_PATH.as_posix()}"
                    ),
                    args.repo,
                )
            releases = index["releases"]
            if args.tag != "latest":
                matches = [entry for entry in releases if entry["tag"] == args.tag]
                if not matches:
                    raise ArchiveV2Error(f"Release tag is not in the archive-v2 index: {args.tag}")
                last = releases.index(matches[0])
                releases = releases[: last + 1]
            if args.list:
                for entry in releases:
                    print(
                        f"{entry['tag']}  seq={entry['sequence']}  "
                        f"assets={entry['assets']}  downloaded={entry['archive_bytes']}"
                    )
                return 0
            directories = [
                _download_release(args.repo, entry, args.cache_dir.resolve())
                for entry in releases
            ]
        store = restore_release_chain(args.dest, directories)
        result = store.stats()
        print(
            f"Restored {len(directories)} archive-v2 release(s) to {store.root}: "
            f"{result.get('objects', 0)} objects"
        )
        return 0
    except (ArchiveV2Error, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"restore-archive-v2: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
