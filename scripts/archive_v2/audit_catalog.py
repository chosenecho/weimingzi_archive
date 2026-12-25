"""Check public release pins and coverage without merging independent streams."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from .publish import load_index
from .release import RELEASE_MANIFEST
from .store import ArchiveV2Error


TARGETS = {("bilibili", "bili_23191782"), ("youtube", "yt_wujixuanshi")}


def _remote(repo, tag):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ArchiveV2Error("Invalid repository")
    process = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases/tags/{tag}"],
        capture_output=True, check=False,
    )
    if process.returncode:
        raise ArchiveV2Error(f"Cannot verify GitHub release {tag}")
    release = json.loads(process.stdout)
    if release["draft"]:
        raise ArchiveV2Error(f"Unpublished release {tag}")
    return {item["name"]: item.get("digest") for item in release["assets"]}


def _coverage(db, catalog, stream, tags, errors):
    videos = set(map(tuple, db.execute(
        "SELECT DISTINCT target_id,item_key FROM records WHERE kind='video'"
    )))
    parents = {}
    if stream == "polished":
        for target, video in videos:
            parent = re.sub(r"_p[0-9]+$", "", video)
            parents.setdefault((target, parent), set()).add((target, video))
    seen, covered = set(), set()
    with (catalog / f"items_{stream}.jsonl").open(encoding="utf-8-sig") as source:
        for line in source:
            item = json.loads(line)
            if "_meta" in item:
                continue
            key = (item["group"], item["item_id"])
            if (item["entity_key"] != f"{key[0]}:{stream}:{key[1]}"
                    or key in seen or item["last_release_tag"] not in tags
                    or not item["file_sizes"] or min(item["file_sizes"].values()) <= 0):
                errors.append(f"{stream}: invalid item {key}")
            seen.add(key)
            parts = parents.get(key, set()) if parents else {key} & videos
            if not parts or len(parts) != item.get("part_count", 1) or parts & covered:
                errors.append(f"{stream}: unmatched part identity {key}")
            covered.update(parts)
    return dict(items=len(seen), covered=len(covered), videos=len(videos),
                uncovered=sorted(f"{t}:{v}" for t, v in videos - covered))


def check_catalog(db, catalog: Path, github: bool) -> dict:
    errors = []
    index = load_index(catalog / "archive-v2-releases.json")
    entries = index["releases"]
    if not entries:
        raise ArchiveV2Error("Empty archive-v2 chain")
    if set(map(tuple, db.execute("SELECT platform,target_id FROM targets"))) - TARGETS:
        errors.append("Unexpected archive target")
    fields = ("tag", "release_type", "base_tag", "parent_tag", "sequence", "manifest_sha256")
    applied = db.execute("SELECT " + ",".join(fields) + " FROM applied_releases ORDER BY sequence")
    if list(map(tuple, applied)) != [tuple(item[k] for k in fields) for item in entries]:
        errors.append("Applied chain does not match release index")
    report = {"errors": errors, "github": github, "assets": 0}
    streams = json.loads((catalog / "releases.json").read_bytes())["streams"]
    for stream in ("archive-v2", "asr", "polished"):
        chain = entries
        name = RELEASE_MANIFEST
        if stream != "archive-v2":
            chain = [streams[stream]["base"], *streams[stream]["deltas"]]
            name = "MANIFEST.json"
            report[stream] = _coverage(db, catalog, stream, {x["tag"] for x in chain}, errors)
        for seq, item in enumerate(chain):
            tag = item["tag"]
            if not re.fullmatch(stream + r"-(base|delta)-[\w.-]+", tag):
                raise ArchiveV2Error("Invalid release tag")
            if seq and (item["parent_tag"] != chain[seq-1]["tag"] or
                        item["sequence"] != seq or item["base_tag"] != chain[0]["tag"]):
                errors.append(f"Broken ancestry: {tag}")
            raw = (catalog.parent / "manifests" / tag / name).read_bytes()
            if sha256(raw).hexdigest() != item["manifest_sha256"]:
                errors.append(f"Manifest checksum mismatch: {tag}")
                continue
            manifest = json.loads(raw)
            if manifest["tag"] != tag or not manifest["assets"]:
                errors.append(f"Invalid manifest: {tag}")
            report["assets"] += len(manifest["assets"])
            if github:
                remote = _remote(index["repository"], tag)
                expected = {a["name"]: a["sha256"] for a in manifest["assets"]}
                expected[name] = item["manifest_sha256"]
                for asset, digest in expected.items():
                    if remote.get(asset) != "sha256:" + digest:
                        errors.append(f"Release asset mismatch: {tag}/{asset}")
    return report
