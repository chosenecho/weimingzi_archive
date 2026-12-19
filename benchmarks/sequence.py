"""Exercise real three-stream packagers with local promotion and zero remote writes."""
from __future__ import annotations

import argparse
import itertools
import json
import runpy
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import compare
import entity_index
import package_delta
import publish_state
import release_metadata
import restore

IDS = ["BV1000000001", "BV1000000002", "BV1000000003"]


def apply(out, dest):
    result = restore.restore_single_release(
        repo="o/r", tag=out.name, work_dir=out, dest_dir=dest, preset="full",
        groups=None, modules=None, tiers=None, online=False, skip_verify=False, list_only=False)
    if result.status != "applied":
        raise AssertionError(result)


def generate(repo, source, dist):
    staged = []

    def promote(packages, root, remote, callback, **options):
        if root != repo or remote != "o/r":
            raise AssertionError("Unexpected publication target")
        compare.artifacts(dist)
        with tempfile.TemporaryDirectory(dir=repo.parent) as td:
            old = Path(td) / "reference"
            shutil.copytree(repo, old, ignore=shutil.ignore_patterns("scripts", "weimingzi-publish.lock"))
            update = runpy.run_path(str(repo / "scripts/release_metadata.py"))["update_repo_metadata"]
            by_stream = {pkg["tag"].split("-")[0]: pkg for pkg in packages}
            update(old, *(by_stream.get(stream) for stream in ("asr", "archive", "polished")))

            def catalog(path):
                data = compare.inventory(path / "catalog")
                stats = json.loads((path / "catalog/stats.json").read_bytes())
                stats.pop("updated_at_utc", None)
                data["stats.json"] = stats
                data["manifests"] = compare.inventory(path / "manifests")
                data["README.md"] = compare.digest(path / "README.md")
                return data

            expected = catalog(old)
            if len(by_stream) == 3:
                # Every nonempty subset can be promoted first without touching the other streams.
                original = catalog(repo)
                for size in range(1, 4):
                    for batch in itertools.combinations(by_stream, size):
                        partial = Path(td) / "-".join(batch)
                        shutil.copytree(repo, partial, ignore=shutil.ignore_patterns("scripts", "weimingzi-publish.lock"))

                        def promote_subset(selected):
                            args = [by_stream[s] if s in selected else None for s in compare.FLAGS]
                            release_metadata.update_repo_metadata(partial, *args)

                        promote_subset(batch)
                        interim = catalog(partial)
                        for stream in by_stream:
                            source = expected if stream in batch else original
                            compare.compare(source["stats.json"]["modules"][stream],
                                            interim["stats.json"]["modules"][stream])
                            prefixes = ("videos_", "articles_", "dynamics_") if stream == "archive" else (stream + "_",)
                            for name in source.keys() | interim.keys():
                                if name == f"items_{stream}.jsonl" or name.startswith(prefixes):
                                    compare.compare({name: source.get(name)}, {name: interim.get(name)})
                        if size < 3:
                            promote_subset(by_stream.keys() - set(batch))
                        compare.compare(expected, catalog(partial))
            callback(repo)
            compare.compare(expected, catalog(repo))
        first = compare.inventory(repo / "catalog")
        callback(repo)
        compare.compare(first, compare.inventory(repo / "catalog"))
        staged.extend(p["out_dir"] for p in packages)

    roots = [x for name, flag in compare.FLAGS.items() for x in (flag, str(source / name))]
    argv = ["package_delta.py", "--publish", "--skip-git-pull", "--repo", "o/r", "--repo-root", str(repo),
            "--dist-root", str(dist), *roots]
    with patch.object(sys, "argv", argv), patch.object(package_delta, "list_remote_release_tags", return_value=set()), \
            patch.object(publish_state, "publish_packages", promote), patch.object(shutil, "which", return_value="mock"):
        if package_delta.main():
            raise AssertionError("Packaging failed")
    return staged


def inspect(dest, stream):
    path = restore.main_database_path(dest, stream)
    tables = {"asr": ["media_items"], "archive": ["videos", "comments", "search_fts"],
              "polished": ["polished_documents"]}[stream]
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return {table: sorted([{k: row[k] for k in row.keys() if k != "id"}
                               for row in db.execute(f"SELECT * FROM {table}")], key=repr) for table in tables}


def exercise(root, mixed=False):
    repo, dest = root / "repo", root / "restore"
    a, b, c = IDS
    if mixed:
        b = "yt-clip-002"
    youtube = {b} if mixed else set()
    all_ids = [a, b, c]
    groups = {vid: compare.YOUTUBE if vid in youtube else compare.GROUP for vid in all_ids}
    compare.seed(root / "start", [a, b], [], 2, youtube=youtube)
    # Compare current baseline and delta behavior; historical readers are exercised separately.
    def checkout_current(target):
        shutil.copytree(compare.ROOT / "scripts", target / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        (target / "README.md").write_text(f"# Test\n{compare.README_TABLE_START}\n{compare.README_TABLE_END}\n", encoding="utf8")
    with patch.object(compare, "checkout", checkout_current):
        compare.initialize(repo, root / "start", [a, b], youtube=youtube)
    for stream in compare.FLAGS:
        apply(root / "base" / stream, dest)
    steps = [(all_ids, [], 2), (all_ids, [b], 2), ([a], [a], 2), (all_ids, [a, b], 0)]
    expected = {a: "初稿0", b: "初稿1"}
    for i, (ids, edits, comments) in enumerate(steps, 1):
        source = root / f"src{i}"
        compare.seed(source, ids, edits, comments, youtube=youtube.intersection(ids))
        for n, vid in enumerate(ids):
            expected[vid] = ("更新" if vid in edits else "初稿") + str(n)
        staged = generate(repo, source, root / f"dist{i}")
        if len(staged) != (1 if i == 4 else 3):
            raise AssertionError([p.name for p in staged])
        for out in staged:
            apply(out, dest)
            apply(out, dest)
        archive = inspect(dest, "archive")
        compare.compare(expected, {row["video_id"]: row["description"] for row in archive["videos"]})
        compare.compare({vid: groups[vid] for vid in expected}, {r["video_id"]: r["target_id"] for r in archive["videos"]})
        if sorted((r["target_id"], r["oid"]) for r in archive["comments"]) != sorted(
                (groups[vid], vid) for vid in expected for _ in range(comments)):
            raise AssertionError("Partial input or explicit replacement mishandled")
        for stream, table in (("asr", "media_items"), ("polished", "polished_documents")):
            if sorted((r["source_group"], r["video_id"]) for r in inspect(dest, stream)[table]) != sorted(
                    (groups[vid], vid) for vid in expected):
                raise AssertionError(f"Lost {stream} entity")
        # Rebuild without access to the promoted indexes after each change in upstream scope.
        with tempfile.TemporaryDirectory(dir=root) as td:
            rebuilt = Path(td)
            shutil.copytree(repo / "manifests", rebuilt / "manifests")
            (rebuilt / "catalog").mkdir()
            shutil.copyfile(repo / "catalog/releases.json", rebuilt / "catalog/releases.json")
            package_delta.bootstrap_indexes(dest, rebuilt, set(compare.FLAGS))
            for stream in compare.FLAGS:
                path = f"catalog/items_{stream}.jsonl"
                def fingerprints(folder):
                    return {key: [r[k] for k in ("content_sha256", "files", "last_release_tag")]
                            for key, r in entity_index.load_item_index(folder / path).items()}
                compare.compare(fingerprints(repo), fingerprints(rebuilt))
        # A partial observation does not remove omitted entities. Reconstruct the
        # independent full input for this step using all previously observed IDs.
        reference = root / f"reference{i}"
        complete = reference / "source"
        updated = [vid for vid, body in expected.items() if body.startswith("更新")]
        compare.seed(complete, all_ids, updated, comments, youtube=youtube)
        checkout_current(reference)
        for stream in compare.FLAGS:
            out = reference / "fresh" / stream
            compare.package(reference, complete, stream, out, "-r2")
            apply(out, reference / "full")
            compare.compare(inspect(reference / "full", stream), inspect(dest, stream))

        def managed_files(directory):
            return {path.relative_to(directory).as_posix(): compare.digest(path)
                    for path in (directory / "data").rglob("*") if path.is_file() and path.suffix != ".db"}

        compare.compare(managed_files(reference / "full"), managed_files(dest))
        import csv
        for path in (reference / "catalog").glob("*.csv"):
            def rows(file):
                with file.open(encoding="utf-8-sig", newline="") as source_file:
                    return sorted(csv.reader(source_file))
            compare.compare({path.name: rows(path)}, {path.name: rows(repo / "catalog" / path.name)})
        print(json.dumps(dict(step=i, tags=[p.name for p in staged], entities=len(expected))), flush=True)
    print("All versions checked against fresh data, catalog, files and FTS.")
    if generate(repo, source, root / "noop"):
        raise AssertionError("Repeated final source should be a no-op")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mixed", action="store_true", help="Include both platforms and omit YouTube in round three")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="wmsequence_") as td:
        exercise(Path(td).resolve(), mixed=args.mixed)
