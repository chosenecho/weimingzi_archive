"""Offline CLI comparison. All mutable roots belong to a temporary directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import reprlib
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
from test_polished import _seed_polish_workspace
from export_policy import ASR_COLUMNS
from package_delta import BILIYT_DDL
from release_metadata import promote_baseline_metadata, README_TABLE_START, README_TABLE_END

GROUP = "bili_23191782"
YOUTUBE = "yt_wujixuanshi"
DATE = "2026-01-05"
FLAGS = {"asr": "--asr-root", "archive": "--biliyt-root", "polished": "--polish-root"}
BASE = "5d927cd"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(root):
    return {p.relative_to(root).as_posix(): digest(p) for p in sorted(root.rglob("*")) if p.is_file()}


def fingerprint(root):
    return hashlib.sha256(json.dumps(inventory(root), sort_keys=True).encode()).hexdigest()


def validate_sources(source, ids):
    checks = [("asr/data/pipeline.db", "media_items", "source_group"),
              ("archive/state/biliyt.db", "videos", "target_id"),
              ("polished/.data/state.db", "videos", "source_group")]
    for relative, table, creator in checks:
        with closing(sqlite3.connect((source / relative).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            actual = conn.execute(f"SELECT {creator},video_id FROM {table} ORDER BY video_id").fetchall()
            if actual != [(GROUP, vid) for vid in ids]:
                raise AssertionError(f"Unexpected upstream entities in {relative}")


def database(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        schema = conn.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        rows = {}
        for kind, name, _ in schema:
            if kind != "table" or name.startswith("search_fts_"):
                continue
            columns = "version,description" if name == "schema_migrations" else "*"
            table = '"' + name.replace('"', '""') + '"'
            rows[name] = sorted(conn.execute(f"SELECT {columns} FROM {table}"), key=repr)
        if "search_fts" in rows:
            for term in ("讨论", "讨论内", "逻辑."):
                rows[term] = sorted(conn.execute("SELECT * FROM search_fts WHERE search_fts MATCH ?",
                                                 ('"' + term + '"',)), key=repr)
        # 5d927cd emitted this empty internal table. Never tolerate any data.
        if "sync_runs" in rows:
            if rows.pop("sync_runs"):
                raise ValueError("Internal sync history in public database")
            schema = [row for row in schema if row[1] != "sync_runs"]
        return schema, rows


def artifacts(out):
    """Verify each digest before comparing SQL contents and non-DB payloads."""
    result = {}
    paths = [out / "MANIFEST.json"] if (out / "MANIFEST.json").exists() else list(out.glob("*/MANIFEST.json"))
    if not paths:
        raise ValueError("No release produced")
    for path in paths:
        manifest = json.loads(path.read_bytes())
        for field in ("raw_bytes", "archive_bytes"):
            if sum(a[field] for a in manifest["assets"]) != manifest["total_" + field]:
                raise ValueError(f"Incorrect {field} total")
        tag = manifest["tag"]
        manifest.pop("created_at_utc", None)
        folder = path.parent
        sums = dict(reversed(line.split()) for line in
                    (folder / "SHA256SUMS.txt").read_text(encoding="utf8").splitlines() if line)
        changes = manifest["changes"]
        if digest(path) != sums[path.name] or changes["sha256"] != sums[changes["name"]]:
            raise ValueError(f"{tag}: checksum file")
        if digest(folder / changes["name"]) != changes["sha256"]:
            raise ValueError(f"{tag}: changes digest")
        # Preserve the original benchmark representation only after checking
        # both real hashes above. No JSON content or record order is discarded.
        if manifest["modules"] != ["polished"] and os.linesep == "\r\n":
            raw = (folder / changes["name"]).read_bytes()
            legacy = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            changes["sha256"] = hashlib.sha256(legacy).hexdigest()
        for asset in manifest["assets"]:
            archive = folder / asset["name"]
            if not digest(archive) == asset["sha256"] == sums[archive.name]:
                raise ValueError(f"{tag}: {archive.name}")
            with tarfile.open(archive) as tar:
                if (archive.stat().st_size != asset["archive_bytes"]
                        or len(tar.getmembers()) != asset["files"]
                        or sum(m.size for m in tar.getmembers()) != asset["raw_bytes"]):
                    raise ValueError(f"Incorrect sizes or file count: {archive.name}")
                for member in tar:
                    key = tag + "/" + member.name
                    if key in result or not member.isfile():
                        raise ValueError(key)
                    data = tar.extractfile(member).read()
                    if member.name.endswith(".db"):
                        with tempfile.TemporaryDirectory() as td:
                            db = Path(td) / "verify.db"
                            db.write_bytes(data)
                            result[key] = database(db)
                        asset.pop("sha256", None)
                        asset.pop("archive_bytes", None)
                        asset.pop("raw_bytes", None)
                        manifest.pop("total_raw_bytes", None)
                        manifest.pop("total_archive_bytes", None)
                    else:
                        result[key] = hashlib.sha256(data).hexdigest()
        result[tag] = manifest
    return result


def compare(expected, actual):
    """Report one divergent key without printing an entire database."""
    for key in sorted(expected.keys() | actual.keys()):
        if key not in expected or key not in actual:
            raise AssertionError(f"Difference at {key}: {'missing' if key in expected else 'unexpected'}")
        left, right = expected[key], actual[key]
        if left == right:
            continue
        if str(key).endswith(".db") and isinstance(left, tuple) and isinstance(right, tuple):
            if left[0] != right[0]:
                raise AssertionError(f"Difference at {key}: SQLite schema")
            for table in sorted(left[1].keys() | right[1].keys()):
                a, b = left[1].get(table), right[1].get(table)
                if a == b:
                    continue
                if table == "comments" and a is not None and b is not None:
                    # Rows sorted by repr include the synthetic ID. Compare public identities separately.
                    def entities(rows):
                        return {(r[1], r[2], r[3], r[5]): r for r in rows if len(r) >= 6}

                    old, new = entities(a), entities(b)
                    for item in sorted(old.keys() | new.keys(), key=repr):
                        if old.get(item) != new.get(item):
                            raise AssertionError(f"Difference at {key}/comments: {item!r}")
                raise AssertionError(f"Difference at {key}/{table}: {reprlib.repr(a)} vs {reprlib.repr(b)}")
        raise AssertionError(f"Difference at {key}: {reprlib.repr(left)} vs {reprlib.repr(right)}")


def staged_metadata(out, stream):
    """Keep per-stream catalog bytes and verify each build's own immutable pins."""
    root = out / "metadata"
    catalog = root / "catalog"
    manifest = out / "MANIFEST.json"
    tag = json.loads(manifest.read_bytes())["tag"]
    result = {}
    for name in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl"):
        if digest(root / "manifests" / tag / name) != digest(out / name):
            raise AssertionError(f"Staged copy differs for {tag}/{name}")
    index = json.loads((catalog / "releases.json").read_bytes())
    base = index["streams"][stream]["base"]
    if base["tag"] != tag or base.pop("manifest_sha256") != digest(manifest):
        raise AssertionError(f"Staged pin differs for {tag}")
    stats = json.loads((catalog / "stats.json").read_bytes())
    stats.pop("updated_at_utc", None)
    result["catalog/stats.json"] = stats
    result["catalog/releases.json"] = index
    for path in catalog.iterdir():
        if path.suffix in (".csv", ".jsonl"):
            result["catalog/" + path.name] = digest(path)
    return result


def seed(root, ids, changed, comments, *, youtube=()):
    archive = root / "archive"
    locations = {GROUP: "bilibili"}
    if youtube:
        locations[YOUTUBE] = "youtube"
    for group, site in locations.items():
        (root / "asr/data/transcripts" / group).mkdir(parents=True)
        (archive / "downloads" / site / group).mkdir(parents=True)
    (archive / "state").mkdir(parents=True)
    polished = []
    with closing(sqlite3.connect(root / "asr/data/pipeline.db")) as a, \
            closing(sqlite3.connect(archive / "state/biliyt.db")) as b:
        a.execute("CREATE TABLE media_items (" + ",".join(f"{k} {v}" for k, v in ASR_COLUMNS.items()) + ")")
        for ddl in BILIYT_DDL:
            b.execute(ddl)
        for i, vid in enumerate(ids):
            group = YOUTUBE if vid in youtube else GROUP
            site = locations[group]
            transcripts = root / "asr/data/transcripts" / group
            videos = archive / "downloads" / site / group
            title = f"逻辑.导论{i}"
            stem = f"{DATE} - {title} [{vid}]"
            body = ("更新" if vid in changed else "初稿") + str(i)
            for ext in (".txt", ".srt"):
                (transcripts / (stem + ext)).write_text(body, encoding="utf8")
            a.execute("""INSERT INTO media_items
                (source_group,video_id,title,video_rel_path,duration_sec,txt_path,srt_path,asr_status)
                VALUES (?,?,?,?,?,?,?,'done')""",
                (group, vid, title, stem + ".mp4", 12., stem + ".txt", stem + ".srt"))
            (videos / (stem + ".info.json")).write_text(json.dumps({"description": body}), encoding="utf8")
            b.execute("""INSERT INTO videos
                (target_id,platform,video_id,title,description,upload_date,info_json_relpath,archived_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (group, site, vid, title, body, DATE, stem + ".info.json", DATE, DATE))
            b.executemany("""INSERT INTO comments
                (target_id,carrier_kind,oid,rtype,rpid,content,fetched_at)
                VALUES (?,'video',?,1,?,?,?)""",
                ((group, vid, str(j), f"讨论内容{j}", DATE) for j in range(comments)))
            polished.append(dict(group=group, file_name=stem + ".md", video_id=vid,
                                 date=DATE, title=title, markdown=f"# {title}\n\n{body}\n"))
        a.commit()
        b.commit()
    _seed_polish_workspace(root / "polished", polished)


def checkout(root):
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for name in subprocess.check_output(["git", "ls-tree", "-r", "--name-only", BASE, "scripts"],
                                        cwd=ROOT, text=True).splitlines():
        if name.endswith(".py"):
            (root / name).write_bytes(subprocess.check_output(["git", "show", f"{BASE}:{name}"], cwd=ROOT))
    (root / "README.md").write_text(f"# Test\n{README_TABLE_START}\n{README_TABLE_END}\n", encoding="utf8")


def run(repo, stream, *args):
    script = "restore" if stream == "restore" else f"package_{stream}"
    cmd = [sys.executable, f"scripts/{script}.py", *map(str, args)]
    start = time.perf_counter()
    p = subprocess.run(cmd, cwd=repo, capture_output=True, encoding="utf8",
                       env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    elapsed = time.perf_counter() - start
    if p.returncode or "skipping." in p.stdout or "uninitialized" in p.stdout:
        raise RuntimeError(f"{cmd}\n{p.stdout}\n{p.stderr}")
    return elapsed, p.stdout


def package(repo, source, stream, out, revision=""):
    tag = stream + "-base-2026.01.05-2026.01.05" + revision
    extra = ["--videos-root", source / "empty"] if stream == "archive" else []
    return run(repo, stream, "package", "--tag", tag, FLAGS[stream], source / stream,
               "--out-dir", out, "--update-repo-metadata", *extra)[0]


def initialize(repo, source, ids, *, youtube=()):
    checkout(repo)
    for stream in FLAGS:
        out = source.parent / "base" / stream
        package(repo, source, stream, out)
        promote_baseline_metadata(out, repo, stream, json.loads((out / "MANIFEST.json").read_bytes()))
        records = (repo / f"catalog/items_{stream}.jsonl").read_bytes().splitlines()
        keys = {json.loads(line).get("entity_key") for line in records}
        kind = "video" if stream == "archive" else stream
        if not all(f"{YOUTUBE if vid in youtube else GROUP}:{kind}:{vid}" in keys for vid in ids):
            raise AssertionError((stream, list(keys)[:5]))


def delta(repo, source, modules, out, changes, cache_hits=None, *, parallel=False):
    roots = [x for stream, flag in FLAGS.items() for x in (flag, source / stream)]
    elapsed, log = run(repo, "delta", "--modules", modules, "--dist-root", out,
                       *roots, *([] if changes else ["--dry-run"]),
                       *(["--parallel"] if parallel else []),
                       *(["--comment-cache"] if cache_hits is not None else []))
    if cache_hits is not None:
        marker = "[archive] Comment cache hits: "
        cache_hits.append(int(log.split(marker)[1].splitlines()[0]))
    if not changes:
        if "No changed" not in log:
            raise AssertionError(log)
        return elapsed, {}
    expected = {f"{GROUP}:{'video' if s == 'archive' else s}:{vid}"
                for s in FLAGS if modules in ("all", s) for vid in changes}
    records = [json.loads(line) for p in out.glob("*/CHANGES.jsonl")
               for line in p.read_bytes().splitlines()]
    if {r.get("entity_key") for r in records} != expected or len(records) != len(expected):
        raise AssertionError((expected, records[:2]))
    return elapsed, {**artifacts(out), **{r["entity_key"]: r for r in records}}


def restored(dest):
    state = json.loads((dest / ".weimingzi-restore.json").read_bytes())["releases"]
    for entry in state.values():
        entry.pop("applied_at_utc", None)
    tree = {"state": state}
    for path in sorted((dest / "data").rglob("*")):
        if path.is_file():
            tree[path.relative_to(dest).as_posix()] = database(path) if path.suffix == ".db" else digest(path)
    return tree


def rollback(root, version):
    """Discard the candidate implementation and rebuild from its staged releases."""
    repo = root / ("rollback-" + version)
    if version == "old":
        checkout(repo)
    else:
        shutil.copytree(root / "new/scripts", repo / "scripts")
        shutil.copyfile(root / "new/README.md", repo / "README.md")
    for stream in FLAGS:
        out = root / "C/new" / stream
        stage = out / "metadata"
        expected_path = stage / f"catalog/items_{stream}.jsonl"
        index = repo / f"catalog/items_{stream}.jsonl"
        shutil.copytree(stage, repo, dirs_exist_ok=True, ignore=shutil.ignore_patterns("items_*.jsonl"))
        if index.exists():
            raise AssertionError("Rollback must start with an absent index")
        with tempfile.TemporaryDirectory(dir=root) as td:
            run(repo, "restore", "--src-dir", out, "--preset", "full", "--dest", td)
            for line in expected_path.read_bytes().splitlines():
                for arc, value in json.loads(line).get("files", {}).items():
                    if digest(Path(td) / arc) != value:
                        raise AssertionError(f"Restored file mismatch: {arc}")
            original = inventory(Path(td))
            run(repo, "delta", "--modules", stream, "--bootstrap-from", td)
            compare(original, inventory(Path(td)))

        def fingerprints(path):
            records = [json.loads(line) for line in path.read_bytes().splitlines()]
            if records[0].get("_meta") != {"schema_version": 1, "initialized": True}:
                raise AssertionError("Missing index header")
            if len({r["entity_key"] for r in records[1:]}) != len(records) - 1 or len(records) < 2:
                raise AssertionError("Empty index or duplicate keys")
            return {r["entity_key"]: (r["content_sha256"], r["files"], r["last_release_tag"])
                    for r in records[1:]}

        rebuilt = fingerprints(index)
        expected = fingerprints(expected_path)
        missing = []
        if version == "old" and stream == "archive":
            # Old bootstrap never scanned generated comments/ files. Require an
            # exact match on every other field and check the files independently.
            for key, (content, files, tag) in expected.items():
                if ":comments:" in key and files and rebuilt.get(key) == (content, {}, tag):
                    missing.append(key)
                    expected[key] = (content, {}, tag)
        compare(expected, rebuilt)
        print(json.dumps(dict(case="rollback", stream=stream, version=version,
                              records=len(rebuilt), missing_mappings=len(missing))), flush=True)


def baseline_result(root, version, stream, out):
    elapsed = package(root / version, root / version / "A", stream, out, "-r2")
    return elapsed, {**artifacts(out), **staged_metadata(out, stream)}


def time_baselines(root, args, inputs):
    streams = FLAGS if "all" in args.modules else args.modules
    for stream in streams:
        times = {"old": [], "new": []}
        reference = None
        for i in range(args.rounds + 1):
            for version in (list(times) if i % 2 == 0 else list(reversed(times))):
                with tempfile.TemporaryDirectory(dir=root) as out:
                    elapsed, result = baseline_result(root, version, stream, Path(out))
                if reference is None:
                    reference = result
                compare(reference, result)
                if i:
                    times[version].append(elapsed)
        if any(fingerprint(root / v / "A") != inputs["A"] for v in times):
            raise AssertionError("Full package modified upstream inputs")
        print(json.dumps(dict(case="C", stream=stream, seconds=times,
                              speedup=statistics.median(times["old"]) / statistics.median(times["new"]))), flush=True)


def check_staged_baseline(out, stream, args):
    """Check individual v2 promises independently of matching the earlier CLI."""
    manifest = json.loads((out / "MANIFEST.json").read_bytes())
    if manifest["schema_version"] != 2 or manifest["release_type"] != "base":
        raise AssertionError("Expected v2 baseline")
    index = out / f"metadata/catalog/items_{stream}.jsonl"
    changes = [json.loads(line) for line in (out / "CHANGES.jsonl").read_bytes().splitlines()]
    if not index.is_file() or not changes:
        raise AssertionError("Missing staged baseline records")
    if stream == "archive":
        comments = [r for r in changes if r["entity_type"] == "comments"]
        if len(comments) != args.size:
            raise AssertionError("Missing seeded comment carrier")
        for record in comments:
            paths = record["files"]
            if len(paths) != 2 or {Path(name).suffix for name in paths} != {".json", ".md"}:
                raise AssertionError("Incomplete comment pair")
            for name, expected in paths.items():
                file = out / "inputs/files" / name
                if digest(file) != expected:
                    raise AssertionError("Comment fingerprint disagrees with frozen output")
                if file.suffix == ".json":
                    rows = json.loads(file.read_bytes())
                    if len(rows) != args.comments or any(r["content"] != "讨论内容" + str(r["rpid"]) for r in rows):
                        raise AssertionError("Comment text does not match seeded SQL")


def replay(root, changes, args):
    """Compare baseline generation and both readers on the same candidate assets."""
    for stream in FLAGS:
        reference = None
        for version in ("old", "new"):
            out = root / "C" / version / stream
            repo = root / version
            before = inventory(repo / "catalog"), inventory(repo / "manifests"), digest(repo / "README.md")
            elapsed, result = baseline_result(root, version, stream, out)
            if before != (inventory(repo / "catalog"), inventory(repo / "manifests"), digest(repo / "README.md")):
                raise AssertionError("Package advanced live metadata before publication")
            check_staged_baseline(out, stream, args)
            if reference is not None:
                compare(reference, result)
            reference = result
            print(json.dumps(dict(case="C", stream=stream, version=version, seconds=elapsed)), flush=True)
    for version in ("old", "new"):
        rollback(root, version)
    dist = root / "changes"
    delta(root / "new", root / "new/B", "all", dist, changes)
    for preset in ("db", "light", "media", "raw", "full"):
        for stream in FLAGS:
            reference = {}
            for version in ("old", "new"):
                with tempfile.TemporaryDirectory(dir=root) as td:
                    dest = Path(td)
                    for stage, src in [("base", root / "base" / stream),
                                       ("delta", next(dist.glob(stream + "-delta-*")))]:
                        elapsed, log = run(root / version, "restore", "--src-dir", src,
                                           "--preset", preset, "--dest", dest)
                        tree = restored(dest)
                        if "saved only" in log or len(tree["state"]) != (1 if stage == "base" else 2):
                            raise AssertionError(log)
                        if version == "old":
                            reference[stage] = tree
                        else:
                            compare(reference[stage], tree)
                        print(json.dumps(dict(case="D", stream=stream, preset=preset,
                                              stage=stage, version=version, seconds=elapsed)), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--size", type=int, default=100)
    parser.add_argument("--changes", type=int, default=10)
    parser.add_argument("--comments", type=int, default=2)
    parser.add_argument("--seed", type=int, default=23191782)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--modules", choices=[*FLAGS, "all"], nargs="+", default=["all"])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--replay", action="store_true", help="Run C and D instead of A and B")
    mode.add_argument("--baseline-only", action="store_true", help="Alternate baseline CLI runs for C")
    parser.add_argument("--comment-cache", action="store_true", help="Measure cold and warm candidate SQL comment cache")
    parser.add_argument("--repeat-cold", action="store_true", help="Measure cache creation and reuse in every A/B pair")
    parser.add_argument("--linked-comments", action="store_true", help="Include video comments in B via aid")
    parser.add_argument("--pair-cache", action="store_true", help="Also time the default path with --comment-cache")
    parser.add_argument("--parallel", action="store_true", help="Run candidate A/B with parallel stream processing")
    parser.add_argument("--pair-parallel", action="store_true", help="Alternate serial and parallel candidate against reference")
    parser.add_argument("--progress", action="store_true", help="Log individual timings to stderr")
    mode.add_argument("--reference", help="Development only: verify candidate against a completed paired A/B JSONL, without reporting speedup")
    args = parser.parse_args()
    if args.repeat_cold and (not args.comment_cache or args.pair_parallel):
        parser.error("--repeat-cold requires --comment-cache without --pair-parallel")
    if args.linked_comments and (args.replay or args.baseline_only or args.comments < 1 or args.modules != ["all"]):
        parser.error("--linked-comments requires A/B with all streams and nonempty comments")
    if args.pair_parallel and (not args.reference or not args.parallel or args.pair_cache or args.modules != ["all"]):
        parser.error("--pair-parallel requires --reference --parallel for all streams, without --pair-cache")
    if args.parallel and (args.replay or args.baseline_only):
        parser.error("--parallel is for A/B only")
    if args.pair_cache and not args.comment_cache:
        parser.error("--pair-cache requires --comment-cache")
    if args.comment_cache and (args.replay or args.baseline_only or set(args.modules) - {"all", "archive"}):
        parser.error("--comment-cache measures A/B with all or archive")
    if not 0 < args.changes <= args.size or args.rounds < 1:
        parser.error("require 0 < changes <= size and rounds >= 1")
    versions = ("old", "new")
    if args.reference:
        meta, *rows = map(json.loads, Path(args.reference).read_bytes().splitlines())
        if (args.replay or meta["baseline"] != BASE or meta["config"].get("reference")
                or any(meta["config"][k] != getattr(args, k) for k in ("size", "changes", "comments", "seed"))
                or any(not row["seconds"].get("old") or not row["seconds"].get("new") for row in rows)):
            parser.error("Reference must be a paired run of the same A/B scenario")
        expected = {(row["modules"], row["case"]): row["output"] for row in rows}
        versions = ("new",)
    ids = [f"BV1{i:09d}" for i in range(args.size)]
    changes = random.Random(args.seed).sample(ids, args.changes)
    with tempfile.TemporaryDirectory(prefix="wmbench_") as td:
        root = Path(td)
        seed(root / "A", ids, [], args.comments)
        seed(root / "B", ids, changes, args.comments)
        if args.linked_comments:
            for case in ("A", "B"):
                with closing(sqlite3.connect(root / case / "archive/state/biliyt.db")) as db, db:
                    db.execute("UPDATE videos SET aid=video_id")
        initialize(root / "old", root / "A", ids)
        shutil.copytree(root / "old", root / "new", ignore=shutil.ignore_patterns("scripts"))
        shutil.copytree(ROOT / "scripts", root / "new/scripts", ignore=shutil.ignore_patterns("__pycache__"))
        inputs = {}
        for case in ("A", "B"):
            inputs[case] = fingerprint(root / case)
            if args.reference and inputs[case] != meta["inputs"][case]:
                raise AssertionError("Reference input mismatch")
            for version in versions:
                source = root / version / case
                shutil.copytree(root / case, source)
                validate_sources(source, ids)
                if fingerprint(source) != inputs[case]:
                    raise AssertionError("Input copy mismatch")
        print(json.dumps(dict(config=vars(args), baseline=BASE, machine=platform.platform(),
                              cpu=platform.processor(), python=sys.version, sqlite=sqlite3.sqlite_version,
                              candidate=inventory(root / "new/scripts"),
                              inputs=inputs, command=["benchmarks/compare.py", *sys.argv[1:]],
                              cache=("SQL comment cache" if args.comment_cache else "no app cache") + ", OS cache uncontrolled")), flush=True)
        if args.replay:
            return replay(root, changes, args)
        if args.baseline_only:
            return time_baselines(root, args, inputs)
        for modules in args.modules:
            for case in ("A", "B"):
                times = {v: [] for v in versions}
                if args.pair_cache:
                    times["cached"] = []
                if args.pair_parallel:
                    times["serial"] = []
                cached_version = "cached" if args.pair_cache else "new"
                reference = None
                hits = [] if args.comment_cache else None
                cold_times = []
                serial_hits = [] if args.comment_cache and args.pair_parallel else None
                if args.comment_cache:
                    cache_path = root / "new/.state/comment-digests.json"
                    cache_path.unlink(missing_ok=True)
                for i in range(args.rounds + 1):
                    for version in (list(times) if i % 2 == 0 else list(reversed(times))):
                        with tempfile.TemporaryDirectory(dir=root) as work:
                            repo = root / ("old" if version == "old" else "new")
                            edits = changes if case == "B" else []
                            if args.repeat_cold and version == cached_version:
                                cache_path.unlink(missing_ok=True)
                                with tempfile.TemporaryDirectory(dir=root) as uncached:
                                    duration, output = delta(repo, repo / case, modules, Path(uncached), edits,
                                                             hits, parallel=args.parallel)
                                if i:
                                    cold_times.append(duration)
                                else:
                                    cold = duration
                                if args.progress:
                                    print(f"{modules} {case} round={i} cold {duration:.3f}s", file=sys.stderr, flush=True)
                            elapsed, result = delta(repo, repo / case, modules,
                                                    Path(work), edits,
                                                    hits if version == cached_version else serial_hits,
                                                    parallel=args.parallel and version in ("new", "cached"))
                            if args.repeat_cold and version == cached_version:
                                compare(output, result)
                            if args.linked_comments and case == "B":
                                _, db_rows = next(v for k, v in result.items() if k.startswith("archive-") and k.endswith(".db"))
                                expected_comments = {(vid, str(j)) for vid in changes for j in range(args.comments)}
                                if {(row[3], row[5]) for row in db_rows["comments"]} != expected_comments:
                                    raise AssertionError("Missing or unrelated comment threads")
                                if {row[2] for row in db_rows["search_fts"] if row[1] == "comment"} != {
                                        f"video:{vid}:{rpid}" for vid, rpid in expected_comments}:
                                    raise AssertionError("Wrong comment search entries")
                            if args.comment_cache and not args.repeat_cold and version == cached_version and not i:
                                cold = elapsed
                            if args.progress:
                                print(f"{modules} {case} round={i} {version} {elapsed:.3f}s",
                                      file=sys.stderr, flush=True)
                            if reference is not None:
                                compare(reference, result)
                            reference = result
                            if i:
                                times[version].append(elapsed)
                if any(fingerprint(root / v / case) != inputs[case] for v in versions):
                    raise AssertionError("CLI modified upstream inputs")
                output = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
                row = dict(case=case, modules=modules, seconds=times, output=output)
                if args.comment_cache:
                    expected_hits = [0, args.size] * (args.rounds + 1) if args.repeat_cold else [0] + [args.size] * args.rounds
                    if hits != expected_hits:
                        raise AssertionError(f"Unexpected comment hits: {hits}")
                    row.update(cache_hits=hits, cold_seconds=cold, cache_bytes=cache_path.stat().st_size)
                    if args.repeat_cold:
                        row["cold_rounds"] = cold_times
                        if not args.reference:
                            row["cold_speedup"] = statistics.median(times["old"]) / statistics.median(cold_times)
                    if args.pair_cache:
                        row["cache_speedup"] = statistics.median(times["new"]) / statistics.median(times["cached"])
                if args.pair_parallel:
                    if serial_hits is not None:
                        if serial_hits != [args.size] * (args.rounds + 1):
                            raise AssertionError(f"Unexpected serial cache hits after shared warmup: {serial_hits}")
                        row["serial_hits"] = serial_hits
                    row["parallel_speedup"] = statistics.median(times["serial"]) / statistics.median(times["new"])
                if args.reference:
                    if expected[modules, case] != output:
                        raise AssertionError(f"Reference output mismatch for {modules} {case}")
                else:
                    row["speedup"] = statistics.median(times["old"]) / statistics.median(times["new"])
                print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
