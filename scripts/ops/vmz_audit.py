"""Read-only VMZ archive audit. Never include raw exceptions, paths or URLs in reports."""

from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
import traceback

if not __package__:
    sys.path.insert(0, "/opt/weimingzi_archive")
from scripts.archive_v2 import ArchiveStore
from scripts.archive_v2.audit import audit as audit_store
from scripts.archive_v2.contract import COMMIT, DIGEST, VERSION, contract_current
if not __package__ and Path(__file__).with_name("contract_check.py").is_file():
    from contract_check import check_sources
else:
    from scripts.archive_v2.contract_check import check_sources
from scripts.archive_v2.publish import INDEX_PATH, load_index
from scripts.archive_v2.release import CHECKSUM_FILE, RELEASE_MANIFEST, RELEASE_FORMAT
from scripts.archive_v2.snapshot import PROJECTION_POLICY_VERSION
from scripts.archive_v2.store import _walk_source, excluded_reason


A = Path("/opt/weimingzi_archive")
STORE = Path("/var/lib/weimingzi/archive-v2")
B = Path("/opt/biliyt")
D = Path("/opt/qwen3-asr-pipeline/data")
BASE = Path("/opt/vmz-ops")
UID = 23191782
G = f"bili_{UID}"
TARGETS = {("bilibili", G), ("youtube", "yt_wujixuanshi")}


def check_contract(upstream, *, online):
    return check_sources(upstream, online=online, expected=DIGEST, version=VERSION, commit=COMMIT)


def timestamp(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def check_manifest(entry):
    # The Git checkout contains only the controls. Check content in the public store.
    folder = A / "manifests" / entry["tag"]
    raw = (folder / RELEASE_MANIFEST).read_bytes()
    if hashlib.sha256(raw).hexdigest() != entry["manifest_sha256"]:
        raise ValueError("manifest digest")
    manifest = json.loads(raw)
    if (
        manifest["format"] != RELEASE_FORMAT
        or manifest["schema_version"] != 1
        or manifest["distribution_kind"] != "public"
        or any(
            manifest[k] != entry[k]
            for k in (
                "tag",
                "sequence",
                "parent_tag",
                "base_tag",
                "release_type",
                "created_at_utc",
            )
        )
    ):
        raise ValueError("manifest metadata")
    sums = [f"{a['sha256']}  {a['name']}" for a in manifest["assets"]]
    sums.append(f"{entry['manifest_sha256']}  {RELEASE_MANIFEST}")
    if sorted(
        (folder / CHECKSUM_FILE).read_text(encoding="utf-8").splitlines()
    ) != sorted(sums):
        raise ValueError("checksums")
    return manifest


def check_source(report, private):
    # Only the production source is mirrored here. Backfill and YouTube are historical.
    with private.connection(read_only=True) as db:
        previous = dict(
            db.execute(
                """
            SELECT relpath,sha256 FROM file_versions JOIN file_seen ON file_version_id=file_versions.id
            WHERE delivery_id=(
                SELECT id FROM deliveries WHERE source_kind IN ('private-upstream-snapshot','upstream-snapshot')
                ORDER BY sequence DESC LIMIT 1
            ) AND platform='bilibili' AND target_id=?""",
                (G,),
            )
        )
    changed = new = 0
    for relpath, path in _walk_source(B / "downloads/bilibili" / G):
        if excluded_reason(relpath):
            continue
        digest = previous.pop(relpath, None)
        if digest is None:
            new += 1
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            changed += 1
    report["source"] = {"new": new, "changed": changed, "missing": len(previous)}
    if new or changed:
        report["pending"].append(f"source files new {new} changed {changed}")
    if previous:
        report["errors"].append(f"missing source files {len(previous)}")


def check_stores(report, public, private):
    errors = report["errors"]
    with public.connection(read_only=True) as db:
        mappings = {
            (r["platform"], r["target_id"], r["relpath"]): r
            for r in db.execute("SELECT * FROM projection_state")
        }
    current = {}
    for name, store in (("public", public), ("private", private)):
        with store.connection(read_only=True) as db:
            report[name + "_contract_current"] = contract_current(db)
            if not report[name + "_contract_current"]:
                errors.append(name + " contract upgrade required")
        current[name] = {
            (r["platform"], r["target_id"], r["relpath"]): r["sha256"]
            for r in store.current_file_versions()
        }
        if not current[name] or any(k[:2] not in TARGETS for k in current[name]):
            errors.append(name + " unexpected or empty archive")
        if report["full"]:
            catalog = A / "catalog"
            check_catalog = name == "public" and (catalog / "releases.json").exists()
            checks = audit_store(store, catalog=catalog if check_catalog else None)
            # Keep raw paths, queries, SQLite diagnostics and payloads out of ops logs.
            report[name + "_integrity"] = {
                "search_rows": checks["search"]["rows"],
                "subtitles_without_text": checks["subtitles_without_text"],
                "failures": checks["failures"],
            }
            if check_catalog:
                report["uncovered"] = {
                    stream: len(checks["catalog"][stream]["uncovered"])
                    for stream in ("asr", "polished")
                }
            for failure in checks["failures"]:
                if failure != "objects":
                    errors.append(f"{name} integrity failure {failure}")
            result = checks["objects"]
            report[name + "_objects"] = result["checked"]
            if result["failures"]:
                errors.append(f"{name} object failures {len(result['failures'])}")
    if current["private"].keys() != mappings.keys() or current["public"].keys() != {
        k for k, r in mappings.items() if r["status"] == "current"
    }:
        errors.append("projection paths mismatch")
    for key, row in mappings.items():
        if (
            row["status"] not in {"current", "omitted"}
            or row["policy_version"] != PROJECTION_POLICY_VERSION
            or row["private_sha256"] != current["private"].get(key)
            or row["public_sha256"] != current["public"].get(key, "")
        ):
            errors.append("projection digest or policy mismatch")
            break
    return current


def publication_key(kind, key):
    # The online account list identifies a video once, while the archive
    # retains one record per part. Do not collapse the underlying records.
    if kind == "video":
        key = re.sub(r"_p[1-9][0-9]*$", "", key)
    return kind, key


def audit_archive(report):
    entries = load_index(A / INDEX_PATH, "chosenecho/weimingzi_archive")["releases"]
    last = entries[-1]
    dates = [timestamp(e["created_at_utc"]) for e in entries[-2:]]
    report.update(
        last_delta=last["tag"], window_start=dates[0] - 3600, last_created=dates[-1]
    )
    public = ArchiveStore(STORE / "public")
    private = ArchiveStore(STORE / "private")
    errors = report["errors"]
    if (STORE / "work/pending.json").exists():
        errors.append("archive-v2 publication incomplete")
    current = check_stores(report, public, private)
    changes = Counter()
    with public.connection(read_only=True) as db:
        applied = list(db.execute("SELECT * FROM applied_releases ORDER BY sequence"))
        fields = (
            "tag",
            "base_tag",
            "parent_tag",
            "sequence",
            "release_type",
            "manifest_sha256",
        )
        if len(applied) != len(entries) or any(
            r[k] != e[k] for r, e in zip(applied, entries) for k in fields
        ):
            errors.append("archive-v2 applied releases mismatch")
        published = {
            publication_key(*row)
            for row in db.execute(
                "SELECT DISTINCT kind,item_key FROM records WHERE platform='bilibili' AND target_id=?",
                (G,),
            )
        }
        for entry in entries if report["full"] else entries[-2:]:
            manifest = check_manifest(entry)
            for op in manifest["operations"]:
                delivery = {
                    (r["platform"], r["target_id"], r["relpath"]): r
                    for r in db.execute(
                        """
                   SELECT fv.* FROM file_versions fv JOIN file_seen fs ON fs.file_version_id=fv.id
                   JOIN deliveries d ON fs.delivery_id=d.id WHERE d.delivery_key=?""",
                        (op["delivery_key"],),
                    )
                }
                if len(delivery) != len(op["files"]):
                    errors.append("release delivery count mismatch")
                for item in op["files"]:
                    key = (op["platform"], op["target_id"], item["relpath"])
                    row = delivery.get(key)
                    if (
                        not row
                        or row["sha256"] != item["sha256"]
                        or row["size"] != item["size"]
                    ):
                        errors.append("release delivery mismatch")
                        break
                    if entry == last:
                        changes[row["role"]] += 1
                        if current["public"].get(key) != item["sha256"]:
                            errors.append("public head mismatch")
                            break
                        if not report["full"]:
                            for name, store in (
                                ("public", public),
                                ("private", private),
                            ):
                                digest = current[name][key]
                                if (
                                    hashlib.sha256(
                                        store.blob_path(digest).read_bytes()
                                    ).hexdigest()
                                    != digest
                                ):
                                    errors.append(name + " object digest mismatch")
    report.update(delta_files=changes.total(), changes=dict(changes))
    check_source(report, private)
    return published, dates


def read_db(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return closing(db)


def load_checked(file, digest):
    buf = file.read_bytes()
    if hashlib.sha256(buf).hexdigest() != digest:
        raise ValueError("Digest mismatch " + file.name)
    return buf


def items(file):
    with file.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def verify_files(row, keys, errors):
    for k in keys:
        f = Path(row[k] or "")
        if not f.is_file() or not f.stat().st_size:
            errors.append("missing " + k + " " + row["video_id"])
        elif k != "audio_path" and "digests" in row.keys():
            load_checked(f, json.loads(row["digests"])[k.split("_")[0]])


def check_profile(report, db, published):
    source = {
        r[0]
        for r in db.execute(
            "SELECT fetched_at FROM profile_snapshots WHERE target_id=?", (G,)
        )
    }
    archived = {key for kind, key in published if kind == "profile_snapshot"}
    pending = source - archived
    report["profile"] = {
        "source": len(source),
        "published": len(archived),
        "pending": len(pending),
    }
    if pending:
        report["pending"].append(f"profile observations {len(pending)}")
    if pending and "last_created" in report:
        overdue = sum(timestamp(t) < report["last_created"] - 86400 for t in pending)
        if overdue:
            report["errors"].append(f"overdue profile observations {overdue}")
    if not source:
        report["errors"].append("missing profile observations")


def run(report):
    from biliyt.bilibili.client import BilibiliWebClient

    errors = report["errors"]
    now = report["timestamp"]
    full = report["full"]
    pub, dates = audit_archive(report)
    since = report["window_start"]
    F = B / "downloads/bilibili" / G
    with read_db(B / "state/biliyt.db") as db:
        check_profile(report, db, pub)
        tables = {
            "video": ("videos", "video_id"),
            "article": ("articles", "cv_id"),
            "dynamic": ("dynamics", "dynamic_id"),
        }
        local = {
            k: {
                str(x[col]): x
                for x in db.execute(f"SELECT * FROM {tab} WHERE target_id=?", (G,))
            }
            for k, (tab, col) in tables.items()
        }
    for kind in ("article", "dynamic"):
        for id, r in local[kind].items():
            folder = F / r["folder_relpath"]
            for f in (
                [folder / (kind + s) for s in (".md", ".json")]
                + [folder / "comments.json", folder / "comments.md"]
                + [F / x for x in json.loads(r["images_json"] or "[]")]
            ):
                if not f.is_file() or not f.stat().st_size:
                    errors.append("missing file " + kind + " " + id)
    for id, r in local["video"].items():
        for col in ("info_json_relpath", "subtitle_relpath", "thumbnail_relpath"):
            if r[col] and not (F / r[col]).is_file():
                errors.append("missing " + col + " " + id)
    asr = {
        r["item_id"].split("_p")[0]
        for r in items(A / "catalog/items_asr.jsonl")
        if r.get("group") == G
    }
    for name in ("pipeline.db", "pipeline-v2.db"):
        with read_db(D / name) as state:
            for r in state.execute(
                "SELECT * FROM media_items WHERE source_group=?", (G,)
            ):
                if r["asr_status"] != "done":
                    errors.append("ASR " + r["asr_status"] + " " + r["video_id"])
                else:
                    verify_files(
                        r, ["txt_path", "srt_path", "json_path", "audio_path"], errors
                    )
                    asr.add(r["video_id"].split("_p")[0])

    online = {k: {} for k in tables}
    with BilibiliWebClient(cookies_file=B / "cookies/bilibili.txt") as c:
        for page in range(1, 201):
            v = c.get_json(
                "https://api.bilibili.com/x/space/wbi/arc/search",
                params={"mid": UID, "pn": page, "ps": 30, "order": "pubdate"},
                signed=True,
                referer=f"https://space.bilibili.com/{UID}/video",
            )
            posts = v["list"]["vlist"]
            online["video"].update({i["bvid"]: int(i["created"]) for i in posts})
            count = int(v["page"]["count"])
            if (
                page * 30 >= count
                or not posts
                or (not full and min(online["video"].values()) < since)
            ):
                break
        if full and len(online["video"]) != count:
            errors.append("video pagination incomplete")
        for page in range(1, 51):
            a = c.get_articles_page(UID, pn=page)
            for item in a.get("articles") or []:
                online["article"][str(item["id"])] = int(item.get("publish_time") or 0)
            if len(online["article"]) >= int(a["count"]):
                break
        if len(online["article"]) != int(a["count"]):
            errors.append("article pagination incomplete")
        off = ""
        for page in range(100):
            d = c.get_dynamics_page(UID, offset=off)
            if not d.get("items"):
                raise ValueError("empty dynamics page")
            stamps = []
            for x in d["items"]:
                ts = int(x["modules"]["module_author"]["pub_ts"])
                if not x["modules"].get("module_tag"):
                    stamps.append(ts)
                if ts >= since:
                    online["dynamic"][x["id_str"]] = ts
            if not d.get("has_more") or (stamps and max(stamps) < since):
                break
            if not d.get("offset") or off == d["offset"]:
                raise ValueError("dynamics pagination stalled")
            off = d["offset"]
        else:
            errors.append("dynamic window truncated")
    for kind, hits in online.items():
        count_key = "published_in_window" if kind == "dynamic" else "checked"
        report[kind] = {
            count_key: len(hits),
            "since_previous": sum(ts >= dates[0] for ts in hits.values()),
            "since_latest": sum(ts >= dates[-1] for ts in hits.values()),
        }
        for id, ts in hits.items():
            published = (kind, id) in pub
            available = id in local[kind] or (
                kind == "video" and any(publication_key(kind, key)[1] == id for key in local[kind])
            )
            if not published and not available:
                (
                    errors
                    if now - ts > (100800 if kind == "video" else 7200)
                    else report["pending"]
                ).append("missing " + kind + " " + id)
            elif not published:
                archived = max(
                    timestamp(row["archived_at"]) for key, row in local[kind].items()
                    if publication_key(kind, key)[1] == id
                )
                (errors if archived < dates[-1] - 86400 else report["pending"]).append(
                    "unpublished " + kind + " " + id
                )
            if kind == "video" and id not in asr and id != "BV11AyUzrEjr":
                (errors if now - ts > 100800 else report["pending"]).append(
                    "missing ASR " + id
                )
    report["no_audio"] = ["BV11AyUzrEjr"]
    report["local_only_dynamics"] = [
        x for x in local["dynamic"] if ("dynamic", x) not in pub
    ]
    for line in items(B / "state/failed.jsonl"):
        if line.get("target_id") == G:
            errors.append("failed queue " + str(line.get("item_type")))


def main(full=False):
    report = {"timestamp": int(time.time()), "full": full, "errors": [], "pending": []}
    try:
        report["contract"] = check_contract(B, online=True)
        report["errors"].extend(report["contract"]["errors"])
        run(report)
    except Exception as exc:
        report["errors"].append(
            type(exc).__name__
            + " at line "
            + str(traceback.extract_tb(exc.__traceback__)[-1].lineno)
        )
    report["finished"] = int(time.time())
    report["status"] = "failed" if report["errors"] else "ok"
    for name in ["latest"] + (["weekly"] if full else []):
        tmp = BASE / (name + ".tmp")
        tmp.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(BASE / (name + ".json"))
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main("--full" in sys.argv))
