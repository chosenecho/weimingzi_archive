"""Local restore evidence, scope coverage and dependency-chain verification.

Public manifests stay unchanged. State v2 associates extracted members with their
verified asset, so a db-only restore does not require unrelated images or text.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import tarfile

from archive_common import GROUPS, atomic_write_json, sha256_file, validate_manifest

STATE_VERSION = 2
TIERS = frozenset({"light", "images", "raw", "full", "db"})


def _path_valid(rel):
    return (isinstance(rel, str) and rel.startswith("data/") and
            not any(c in rel for c in "\\:") and
            not any(part in ("", ".", "..") for part in rel.split("/")))


def _scope_valid(scope):
    return (isinstance(scope, dict) and scope.get("preset") in ("light", "media", "raw", "full", "db")
            and isinstance(scope.get("groups"), list) and bool(scope["groups"])
            and all(isinstance(g, str) for g in scope["groups"]) and set(scope["groups"]).issubset(GROUPS)
            and isinstance(scope.get("tiers"), list) and bool(scope["tiers"])
            and all(isinstance(t, str) for t in scope["tiers"]) and set(scope["tiers"]).issubset(TIERS))


def scope_covers(record, scope):
    return any(set(scope["groups"]).issubset(s["groups"]) and
               set(scope["tiers"]).issubset(s["tiers"]) for s in record.get("scopes", []))


def load_state(path):
    path = Path(path)
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"schema_version": STATE_VERSION, "releases": {}}
    if not isinstance(state, dict) or state.get("schema_version") not in (1, STATE_VERSION) or not isinstance(state.get("releases"), dict):
        raise ValueError("Unsupported restore state schema")
    for tag, record in state["releases"].items():
        if not isinstance(record, dict) or not isinstance(tag, str) or not re.fullmatch(r"[a-zA-Z0-9._-]+", tag):
            raise ValueError("Invalid restore state release")
        if not re.fullmatch(r"[a-f0-9]{64}", str(record.get("manifest_sha256", ""))):
            raise ValueError("Invalid restore state manifest digest")
        if record.get("db_schema_version") != 1 or not isinstance(record.get("scopes"), list) or not all(_scope_valid(s) for s in record["scopes"]):
            raise ValueError("Invalid restore state scope/schema")
        if not isinstance(record.get("assets"), dict) or not all(re.fullmatch(r"[a-f0-9]{64}", str(v)) for v in record["assets"].values()):
            raise ValueError("Invalid restore state assets")
        if not isinstance(record.get("files", []), list) or not all(_path_valid(r) for r in record.get("files", [])):
            raise ValueError("Invalid restore state file paths")
        parent = record.get("parent_tag")
        if parent is not None and (not isinstance(parent, str) or not re.fullmatch(r"[a-zA-Z0-9._-]+", parent)):
            raise ValueError("Invalid restore state parent")
        if type(record.get("sequence", 0)) is not int or record.get("sequence", 0) < 0:
            raise ValueError("Invalid restore state sequence")
        if state["schema_version"] == STATE_VERSION and record.get("provenance") != "legacy-unverified":
            members = record.get("asset_members")
            if not isinstance(members, dict) or set(members) != set(record["assets"]):
                raise ValueError("Invalid restore state asset membership")
            for name, item in members.items():
                if (not isinstance(item, dict) or item.get("sha256") != record["assets"][name]
                    or item.get("module") not in ("asr", "archive", "polished")
                    or item.get("group") not in GROUPS | {"_meta"} or item.get("tier") not in TIERS
                    or not isinstance(item.get("kind"), str) or not isinstance(item.get("files"), list)
                    or not all(_path_valid(r) for r in item["files"])):
                    raise ValueError("Invalid restore state asset membership")
            if set(record.get("files", [])) != {r for item in members.values() for r in item["files"]}:
                raise ValueError("Restore files differ from asset membership")
    pending = state.get("in_progress")
    if pending is not None and (not isinstance(pending, dict) or pending.get("step") not in ("prepare", "apply")
        or not re.fullmatch(r"[a-zA-Z0-9._-]+", str(pending.get("tag", "")))
        or not re.fullmatch(r"[a-f0-9]{64}", str(pending.get("manifest_sha256", ""))) or not _scope_valid(pending.get("scope"))):
        raise ValueError("Invalid in-progress restore state")
    return state


def asset_evidence(asset, paths):
    return {**{key: asset[key] for key in ("sha256", "module", "group", "tier", "kind")}, "files": sorted(set(paths))}


def _cached_evidence(tag, record, roots, validate_paths):
    for folder in roots:
        manifest_path = folder / "MANIFEST.json"
        if not manifest_path.is_file() or sha256_file(manifest_path) != record["manifest_sha256"]:
            continue
        manifest = validate_manifest(json.loads(manifest_path.read_text(encoding="utf-8")))
        if manifest["tag"] != tag:
            continue
        assets = {a["name"]: a for a in manifest["assets"]}
        evidence = {}
        for name, digest in record["assets"].items():
            asset = assets.get(name)
            if not asset or asset["sha256"] != digest:
                break
            archive = folder / name
            if archive.is_symlink() or not archive.is_file() or sha256_file(archive) != digest:
                break
            with tarfile.open(archive, "r:gz") as tar:
                entries = tar.getmembers()
                if any(not (m.isfile() or m.isdir()) or "\\" in m.name or ":" in m.name or ".." in m.name.split("/") for m in entries):
                    raise ValueError("Unsafe cached restore archive")
                paths = [m.name for m in entries if m.isfile()]
            validate_paths(paths, asset, manifest.get("release_type", "base"))
            evidence[name] = asset_evidence(asset, paths)
        else:
            if {r for item in evidence.values() for r in item["files"]} == set(record.get("files", [])):
                return evidence
    return None


def upgrade_state(state, state_path, work_dir, validate_paths):
    """Preserve v1 once; incomplete evidence stays explicitly unverified.

    Only existing caches are read. Replaying a baseline can replace unverified
    records without needing the old archives or changing in-progress identity.
    """
    if state["schema_version"] == STATE_VERSION:
        return state
    upgraded = copy.deepcopy(state)
    backup = Path(state_path).with_name(Path(state_path).name + ".v1.bak")
    if not backup.exists():
        atomic_write_json(backup, state)
    for tag, record in upgraded["releases"].items():
        roots = [Path(state_path).parent / ".weimingzi-restore-cache" / tag,
                 Path(work_dir).parent / tag, Path(work_dir)]
        evidence = _cached_evidence(tag, record, roots, validate_paths)
        if evidence is None:
            record["provenance"] = "legacy-unverified"
        else:
            record["asset_members"] = evidence
            # v1 stored a union, not application order. Any earlier scope may
            # have been replayed last; only their intersection is established.
            scopes = record["scopes"]
            groups = set.intersection(*(set(s["groups"]) for s in scopes)) if scopes else set()
            tiers = set.intersection(*(set(s["tiers"]) for s in scopes)) if scopes else set()
            record["scopes"] = ([{"preset": scopes[-1]["preset"], "groups": sorted(groups),
                                   "tiers": sorted(tiers)}] if groups and tiers else [])
    # Old restores allowed a different baseline to overwrite the shared main
    # database without invalidating the previous chain. Caches cannot establish
    # which root owns those rows, even if each recorded scope is full.
    for module in ("asr", "archive", "polished"):
        records = {tag: record for tag, record in upgraded["releases"].items()
                   if tag.startswith(module + "-")}
        if sum(not record.get("parent_tag") for record in records.values()) > 1:
            for record in records.values():
                record["provenance"] = "legacy-unverified"
    upgraded["schema_version"] = STATE_VERSION
    atomic_write_json(state_path, upgraded)
    return upgraded


def verify_dependency_files(state, dependency, scope, destination, pins=None, expected_base=None):
    """Verify every ancestor and only the requested asset scope; no mutation."""
    seen, current, child_sequence = set(), dependency, None
    while current:
        if current in seen:
            raise RuntimeError("Restore dependency cycle; restore the matching baseline and replay its delta chain in order")
        seen.add(current)
        record = state["releases"].get(current)
        if not record or not scope_covers(record, scope):
            raise RuntimeError(f"Required restore plan: missing matching preset/groups for ancestor {current}; restore the matching baseline and replay its delta chain in order")
        if record.get("provenance") == "legacy-unverified" or "asset_members" not in record:
            raise RuntimeError(f"Legacy restore evidence incomplete for {current}; restore the matching baseline and replay its delta chain in order, or use a new destination")
        if pins and current in pins and record["manifest_sha256"] != pins[current]:
            raise ValueError(f"Ancestor manifest digest differs from release index: {current}")
        if expected_base and (record.get("base_tag") or current) != expected_base:
            raise ValueError("Ancestor belongs to another base")
        sequence = record.get("sequence", 0)
        if child_sequence is not None and sequence + 1 != child_sequence:
            raise ValueError("Ancestor sequence does not follow local chain")
        child_sequence = sequence
        for asset in record["asset_members"].values():
            if asset["group"] != "_meta" and asset["group"] not in scope["groups"]:
                continue
            selected = "db" in scope["tiers"] if asset["kind"] == "sqlite-db" else asset["tier"] in scope["tiers"]
            if not selected:
                continue
            for rel in asset["files"]:
                # Mutable main databases have dedicated structural preflight in
                # restore, after the prepare journal is durable.
                if asset["kind"] == "sqlite-db" and not rel.startswith("data/db/deltas/"):
                    continue
                path = Path(destination) / rel
                # Reject links even when their target is inside the destination.
                if any(p.is_symlink() for p in [path, *path.parents] if p != Path(destination).parent):
                    raise RuntimeError(f"Restore dependency file is linked: {rel} ({current})")
                if Path(destination).resolve() not in path.resolve().parents or not path.is_file():
                    raise RuntimeError(f"Restore dependency file missing: {rel} ({current}); restore the matching baseline and replay its delta chain in order")
        parent = record.get("parent_tag")
        if not parent and (sequence != 0 or (expected_base and current != expected_base)):
            raise ValueError("Restore dependency chain does not end at its baseline")
        current = parent
