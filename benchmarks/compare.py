"""Shared offline fixtures and result comparisons for repository tests."""
# ruff: noqa: E402
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]

from export_policy import ASR_COLUMNS
from release_metadata import (README_TABLE_END, README_TABLE_START,
                              promote_baseline_metadata)
from test_polished import _seed_polish_workspace

GROUP = "bili_23191782"
YOUTUBE = "yt_wujixuanshi"
DATE = "2026-01-05"
FLAGS = {"asr": "--asr-root", "polished": "--polish-root"}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(root):
    return {
        path.relative_to(root).as_posix(): digest(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def database(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        schema = conn.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
        rows = {}
        for kind, name, _ in schema:
            if kind != "table" or name.startswith("search_fts_"):
                continue
            table = '"' + name.replace('"', '""') + '"'
            rows[name] = sorted(conn.execute(f"SELECT * FROM {table}"), key=repr)
        return schema, rows


def artifacts(out):
    """Verify release controls and compare database rows or payload digests."""
    result = {}
    manifests = (
        [out / "MANIFEST.json"]
        if (out / "MANIFEST.json").exists()
        else list(out.glob("*/MANIFEST.json"))
    )
    if not manifests:
        raise ValueError("No release produced")
    for path in manifests:
        manifest = json.loads(path.read_bytes())
        for field in ("raw_bytes", "archive_bytes"):
            if sum(asset[field] for asset in manifest["assets"]) != manifest["total_" + field]:
                raise ValueError(f"Incorrect {field} total")
        tag = manifest["tag"]
        manifest.pop("created_at_utc", None)
        folder = path.parent
        sums = dict(
            reversed(line.split())
            for line in (folder / "SHA256SUMS.txt").read_text(encoding="utf8").splitlines()
            if line
        )
        changes = manifest["changes"]
        if digest(path) != sums[path.name] or changes["sha256"] != sums[changes["name"]]:
            raise ValueError(f"{tag}: checksum file")
        if digest(folder / changes["name"]) != changes["sha256"]:
            raise ValueError(f"{tag}: changes digest")
        for asset in manifest["assets"]:
            archive = folder / asset["name"]
            if not digest(archive) == asset["sha256"] == sums[archive.name]:
                raise ValueError(f"{tag}: {archive.name}")
            with tarfile.open(archive) as tar:
                members = tar.getmembers()
                if (
                    archive.stat().st_size != asset["archive_bytes"]
                    or len(members) != asset["files"]
                    or sum(member.size for member in members) != asset["raw_bytes"]
                ):
                    raise ValueError(f"Incorrect sizes or file count: {archive.name}")
                for member in members:
                    key = tag + "/" + member.name
                    if key in result or not member.isfile():
                        raise ValueError(key)
                    data = tar.extractfile(member).read()
                    if member.name.endswith(".db"):
                        with tempfile.TemporaryDirectory() as temporary:
                            db = Path(temporary) / "verify.db"
                            db.write_bytes(data)
                            result[key] = database(db)
                        for field in ("sha256", "archive_bytes", "raw_bytes"):
                            asset.pop(field, None)
                        manifest.pop("total_raw_bytes", None)
                        manifest.pop("total_archive_bytes", None)
                    else:
                        result[key] = hashlib.sha256(data).hexdigest()
        result[tag] = manifest
    return result


def compare(expected, actual):
    """Report one divergent value without printing an entire database."""
    for key in sorted(expected.keys() | actual.keys()):
        if key not in expected or key not in actual:
            raise AssertionError(
                f"Difference at {key}: {'missing' if key in expected else 'unexpected'}"
            )
        if expected[key] != actual[key]:
            raise AssertionError(
                f"Difference at {key}: {expected[key]!r} vs {actual[key]!r}"
            )


def seed(root, ids, changed, comments, *, youtube=()):
    del comments  # Retained in the fixture signature for existing callers.
    locations = {GROUP: "bilibili"}
    if youtube:
        locations[YOUTUBE] = "youtube"
    for group in locations:
        (root / "asr/data/transcripts" / group).mkdir(parents=True)
    polished = []
    with closing(sqlite3.connect(root / "asr/data/pipeline.db")) as db:
        db.execute(
            "CREATE TABLE media_items ("
            + ",".join(f"{key} {value}" for key, value in ASR_COLUMNS.items())
            + ")"
        )
        for index, video_id in enumerate(ids):
            group = YOUTUBE if video_id in youtube else GROUP
            transcripts = root / "asr/data/transcripts" / group
            title = f"逻辑.导论{index}"
            stem = f"{DATE} - {title} [{video_id}]"
            body = ("更新" if video_id in changed else "初稿") + str(index)
            for suffix in (".txt", ".srt"):
                (transcripts / (stem + suffix)).write_text(body, encoding="utf8")
            db.execute(
                """INSERT INTO media_items
                (source_group,video_id,title,video_rel_path,duration_sec,
                 txt_path,srt_path,asr_status)
                VALUES (?,?,?,?,?,?,?,'done')""",
                (
                    group,
                    video_id,
                    title,
                    stem + ".mp4",
                    12.0,
                    stem + ".txt",
                    stem + ".srt",
                ),
            )
            polished.append(
                dict(
                    group=group,
                    file_name=stem + ".md",
                    video_id=video_id,
                    date=DATE,
                    title=title,
                    markdown=f"# {title}\n\n{body}\n",
                )
            )
        db.commit()
    _seed_polish_workspace(root / "polished", polished)


def checkout(root):
    shutil.copytree(
        ROOT / "scripts",
        root / "scripts",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (root / "README.md").write_text(
        f"# Test\n{README_TABLE_START}\n{README_TABLE_END}\n",
        encoding="utf8",
    )


def run(repo, stream, *args):
    script = "restore" if stream == "restore" else f"package_{stream}"
    command = [sys.executable, f"scripts/{script}.py", *map(str, args)]
    completed = subprocess.run(
        command,
        cwd=repo,
        capture_output=True,
        encoding="utf8",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if completed.returncode or "skipping." in completed.stdout or "uninitialized" in completed.stdout:
        raise RuntimeError(f"{command}\n{completed.stdout}\n{completed.stderr}")
    return completed.stdout


def package(repo, source, stream, out, revision=""):
    if stream not in FLAGS:
        raise ValueError(f"Unsupported stream: {stream}")
    tag = stream + "-base-2026.01.05-2026.01.05" + revision
    return run(
        repo,
        stream,
        "package",
        "--tag",
        tag,
        FLAGS[stream],
        source / stream,
        "--out-dir",
        out,
        "--update-repo-metadata",
    )


def apply(out, dest):
    import restore

    result = restore.restore_single_release(
        repo="o/r",
        tag=out.name,
        work_dir=out,
        dest_dir=dest,
        preset="full",
        groups=None,
        modules=None,
        tiers=None,
        online=False,
        skip_verify=False,
        list_only=False,
    )
    if result.status != "applied":
        raise AssertionError(result)


def initialize(repo, source, ids, *, youtube=()):
    checkout(repo)
    for stream in FLAGS:
        out = repo.parent / "base" / stream
        package(repo, source, stream, out)
        promote_baseline_metadata(
            out,
            repo,
            stream,
            json.loads((out / "MANIFEST.json").read_bytes()),
        )
        records = (repo / f"catalog/items_{stream}.jsonl").read_bytes().splitlines()
        keys = {json.loads(line).get("entity_key") for line in records}
        if not all(
            f"{YOUTUBE if video_id in youtube else GROUP}:{stream}:{video_id}" in keys
            for video_id in ids
        ):
            raise AssertionError((stream, list(keys)[:5]))
