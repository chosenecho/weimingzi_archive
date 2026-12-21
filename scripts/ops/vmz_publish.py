"""Validate ASR pipeline v2 transcripts and package an isolated ASR snapshot."""

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/opt/weimingzi_archive")
DATA = Path("/opt/qwen3-asr-pipeline/data")
GROUP = "bili_23191782"


def snapshot(data, root):
    out = root / "data"
    dest = out / "transcripts" / GROUP
    dest.mkdir(parents=True)
    # v1 is immutable. Block publishing if any legacy VMZ result is missing from the catalog.
    known = {
        json.loads(line).get("entity_key")
        for line in (REPO / "catalog/items_asr.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    }
    with closing(
        sqlite3.connect((DATA / "pipeline.db").as_uri() + "?mode=ro", uri=True)
    ) as old:
        for (vid,) in old.execute(
            "select video_id from media_items where source_group=? and asr_status='done'",
            (GROUP,),
        ):
            if f"{GROUP}:asr:{vid}" not in known:
                raise ValueError(f"Unpublished v1 transcript: {vid}")
    with (
        closing(
            sqlite3.connect((data / "pipeline-v2.db").as_uri() + "?mode=ro", uri=True)
        ) as src,
        closing(sqlite3.connect(out / "pipeline.db")) as db,
    ):
        src.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE media_items(id INTEGER PRIMARY KEY,source_group TEXT,video_id TEXT,
                 title TEXT,video_rel_path TEXT,duration_sec REAL,txt_path TEXT,srt_path TEXT,
                 json_path TEXT,asr_status TEXT,asr_finished_at TEXT, UNIQUE(source_group,video_id))""")
        for r in src.execute(
            "SELECT * FROM media_items WHERE source_group=? AND asr_status='done'",
            (GROUP,),
        ):
            checks = json.loads(r["digests"])
            names = []
            for ext in ("txt", "srt", "json"):
                f = Path(r[ext + "_path"])
                if (
                    f.is_symlink()
                    or f.resolve().parent != (data / "transcripts-v2" / GROUP).resolve()
                    or f.suffix != "." + ext
                ):
                    raise ValueError("Unexpected transcript path")
                buf = f.read_bytes()
                if not buf or hashlib.sha256(buf).hexdigest() != checks[ext]:
                    raise ValueError("Transcript integrity failure: " + r["video_id"])
                with (dest / f.name).open("xb") as target:
                    target.write(buf)
                names.append(f.name)
            stamp = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).isoformat()
            db.execute(
                "INSERT INTO media_items VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["id"],
                    GROUP,
                    r["video_id"],
                    r["title"],
                    r["video_rel_path"],
                    r["duration_sec"],
                    *names,
                    "done",
                    stamp,
                ),
            )
        db.commit()


def fixture(root):
    # Offline test record. The test branch only packages to a temporary directory.
    data = root / "fixture"
    folder = data / "transcripts-v2" / GROUP
    folder.mkdir(parents=True)
    stem = "2026-12-13 - Test [BV0000000000]"
    paths = []
    hashes = {}
    for ext, body in [
        ("txt", "test"),
        ("srt", "1\n00:00:00,000 --> 00:00:01,000\ntest\n"),
        ("json", '{"text":"test"}'),
    ]:
        f = folder / (stem + "." + ext)
        f.write_text(body)
        paths.append(str(f))
        hashes[ext] = hashlib.sha256(f.read_bytes()).hexdigest()
    with closing(sqlite3.connect(data / "pipeline-v2.db")) as db:
        db.execute(
            "CREATE TABLE media_items(id,source_group,video_id,title,video_rel_path,duration_sec,txt_path,srt_path,json_path,asr_status,digests)"
        )
        db.execute(
            "INSERT INTO media_items VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                GROUP,
                "BV0000000000",
                stem,
                stem + ".mp4",
                1,
                *paths,
                "done",
                json.dumps(hashes),
            ),
        )
        db.commit()
    return data


def run(mode):
    import fcntl

    if mode not in ("--publish", "--dry-run", "--test"):
        raise ValueError("Use --dry-run, --test or --publish")
    test = mode == "--test"
    with tempfile.TemporaryDirectory(prefix="vmz-export-") as tmp:
        root = Path(tmp)
        with open("/opt/biliyt-asr-job/runtime/.job.lock", "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            snapshot(fixture(root) if test else DATA, root)
        repo = REPO
        if test:
            repo = root / "repo"
            for name in ("catalog", "manifests", "scripts"):
                shutil.copytree(REPO / name, repo / name)
        args = [
            sys.executable,
            str(repo / "scripts/package_delta.py"),
            "--modules",
            "asr",
        ]
        if not test:
            args += [mode]
        args += ["--asr-root", str(root), "--repo-root", str(repo)]
        subprocess.run(args, cwd=repo, check=True)
        if test and not list(repo.rglob("*.tar.gz")):
            raise RuntimeError("Expected a test package")


if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv) > 1 else "--dry-run")
