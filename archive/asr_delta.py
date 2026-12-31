"""Build ASR increments exclusively from committed upstream transcripts."""

import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

from github_release import GitHub, release_text
from privacy import ensure_public
from storage import require

REPO = "chosenecho/weimingzi_archive"
BASE = "asr-base-2017.12.14-2026.12.21"
BASE_SHA = "360804bca59d4597d3e4fd6476274547b8a69123b44c2da1d2092ca1383c15cb"
FIRST_DAY = "2026-12-31"
GROUP = "bili_23191782"
TAG = r"asr-delta-\d{4}\.\d\d\.\d\d-\d{4}\.\d\d\.\d\d(?:-r[2-9]\d*|-r1\d+)?"
LIMIT = 450 * 1024**2


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()


def public_keys():
    data = subprocess.check_output(
        [
            "gh",
            "release",
            "download",
            BASE,
            "-R",
            REPO,
            "-p",
            "ASR-INDEX.csv",
            "-O",
            "-",
        ],
        timeout=120,
    )
    require(sha(data) == BASE_SHA, "unexpected ASR baseline")
    keys = {
        (r[2], r[5])
        for r in list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))[1:]
    }
    require(len(keys) == 2090, "incomplete baseline")
    return keys


def check_scope(rows, keys):
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat()
    for row in rows:
        require(FIRST_DAY <= row["pub"] <= today, "out of scope date")
        require((GROUP, row["item"]) not in keys, "already in ASR baseline")


def validate(row):
    require(
        set(row) == {"item", "pub", "title", "text", "srt", "result"},
        "unexpected delivery fields",
    )
    require(
        re.fullmatch(r"BV[A-Za-z0-9]{10}(?:_p[1-9]\d*)?", row["item"]), "invalid BV"
    )
    require(dt.date.fromisoformat(row["pub"]).isoformat() == row["pub"], "invalid date")
    require(
        isinstance(row["title"], str) and 0 < len(row["title"]) <= 240, "invalid title"
    )
    result = row["result"]
    require(
        set(result)
        == {"model", "language", "text", "duration_sec", "segments", "words"},
        "unexpected transcript fields",
    )
    duration = result["duration_sec"]
    require(0 < duration <= 28801 and math.isfinite(duration), "duration invalid")
    require(
        result["text"].strip() == row["text"].strip() and row["text"].strip(),
        "empty or inconsistent text",
    )
    require(
        "-->" in row["srt"] and result["segments"] and result["words"],
        "alignment missing",
    )
    require(
        all(isinstance(result[k], str) for k in ("model", "language")),
        "invalid model metadata",
    )

    def timestamps(items, nested=False):
        require(isinstance(items, list), "invalid alignment")
        last = 0
        for item in items:
            require(
                set(item)
                <= (
                    {"start", "end", "text", "id", "words"}
                    if nested
                    else {"start", "end", "text"}
                )
                and type(item.get("id", 0)) is int
                and isinstance(item["text"], str)
                and last <= item["start"] <= item["end"] <= duration + 1,
                "invalid timestamp",
            )
            last = item["start"]
            if nested and item.get("words") is not None:
                timestamps(item["words"])

    timestamps(result["segments"], True)
    timestamps(result["words"])
    ensure_public(row)
    return duration


def pack(dest, stem, entries, group, kind):
    name = stem + ".tar.gz"
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for path, data in entries.items():
            info = tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    compressed = gzip.compress(stream.getvalue(), compresslevel=6, mtime=0)
    (dest / name).write_bytes(compressed)
    with tarfile.open(dest / name) as check:
        require(check.getnames() == list(entries), "unexpected members")
        for member in check:
            require(
                member.isfile()
                and check.extractfile(member).read() == entries[member.name],
                "corrupt package",
            )
    return dict(
        name=name,
        module="asr",
        group=group,
        kind=kind,
        tier="full" if kind == "word-json" else "light",
        files=len(entries),
        raw_bytes=sum(map(len, entries.values())),
        archive_bytes=len(compressed),
        sha256=sha(compressed),
    )


def build(batch, dest):
    require(
        re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", batch["created"]),
        "bad creation time",
    )
    rows = batch["rows"]
    require(
        rows and len({r["item"] for r in rows}) == len(rows),
        "duplicate or empty delivery",
    )
    require(len(encode(batch)) <= LIMIT, "batch too large")
    parent, seq, tag = batch["parent"], batch["sequence"], batch["tag"]
    require(
        type(seq) is int
        and ((seq == 1 and parent == BASE) or (seq > 1 and re.fullmatch(TAG, parent))),
        "bad parent",
    )
    start, end = min(r["pub"] for r in rows), max(r["pub"] for r in rows)
    require(
        re.fullmatch(TAG, tag)
        and tag.split("-r")[0]
        == "asr-delta-" + start.replace("-", ".") + "-" + end.replace("-", ".")
        and tag != parent,
        "bad tag",
    )
    dest.mkdir()
    texts, words, changes = {}, {}, []
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "index.db"
        db = sqlite3.connect(file)
        db.execute(
            "create table media_items(id integer primary key,source_group text,video_id text,title text,duration_sec real,asr_status text,txt_path text,srt_path text,json_path text,unique(source_group,video_id))"
        )
        for row in rows:
            duration = validate(row)
            key = row["item"]
            label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", row["title"])[:55]
            stem = f"data/transcripts/{GROUP}/{row['pub']} - {label} [{key}]"
            paths = [stem + "." + ext for ext in ("txt", "srt", "json")]
            payload = [
                row["text"].encode(),
                row["srt"].encode(),
                encode(row["result"]) + b"\n",
            ]
            texts.update(zip(paths[:2], payload[:2]))
            words[paths[2]] = payload[2]
            title = Path(stem + ".txt").stem
            db.execute(
                "insert into media_items values(NULL,?,?,?,?,?,?,?,?)",
                (GROUP, key, title, duration, "done", *paths),
            )
            content = dict(
                video_id=key, title=title, duration_sec=duration, asr_status="done"
            )
            changes.append(
                encode(
                    dict(
                        entity_key=f"{GROUP}:asr:{key}",
                        entity_type="asr",
                        group=GROUP,
                        item_id=key,
                        duration_sec=duration,
                        fingerprint_version=1,
                        operation="add",
                        last_release_tag=tag,
                        content_sha256=sha(encode(content)),
                        files=dict(zip(paths, map(sha, payload))),
                        file_sizes=dict(zip(paths, map(len, payload))),
                    )
                )
            )
        db.commit()
        require(
            db.execute("pragma integrity_check").fetchone() == ("ok",), "invalid index"
        )
        db.close()
        index = {f"data/db/deltas/asr_pipeline-{tag}.db": file.read_bytes()}
    assets = [
        pack(dest, f"{tag}-{GROUP}-text", texts, GROUP, "text+srt"),
        pack(dest, f"{tag}-{GROUP}-json", words, GROUP, "word-json"),
        pack(dest, tag + "-pipeline-db", index, "_meta", "sqlite-db"),
    ]
    content = b"\n".join(changes) + b"\n"
    (dest / "CHANGES.jsonl").write_bytes(content)
    manifest = dict(
        tag=tag,
        base_tag=BASE,
        parent_tag=parent,
        sequence=seq,
        repo=REPO,
        schema_version=2,
        db_schema_version=1,
        release_type="delta",
        modules=["asr"],
        groups=[GROUP],
        date_range=dict(start=start, end=end),
        created_at_utc=batch["created"],
        assets=assets,
        changes=dict(name="CHANGES.jsonl", sha256=sha(content)),
        total_archive_bytes=sum(a["archive_bytes"] for a in assets),
        total_raw_bytes=sum(a["raw_bytes"] for a in assets),
    )
    ensure_public(manifest)
    (dest / "MANIFEST.json").write_bytes(encode(manifest) + b"\n")
    (dest / "SHA256SUMS.txt").write_bytes(
        "".join(
            f"{sha(f.read_bytes())}  {f.name}\n" for f in sorted(dest.iterdir())
        ).encode()
    )
    return manifest


def transfer(command):
    config = json.loads(os.environ["WMZ_ASR_SSH"])
    require(re.fullmatch("[a-zA-Z0-9.-]+", config["host"]), "bad host")
    with tempfile.TemporaryDirectory() as tmp:
        identity = Path(tmp) / "key"
        hosts = Path(tmp) / "hosts"
        identity.write_text(config["key"], encoding="ascii")
        identity.chmod(0o600)
        hosts.write_text(config["known"], encoding="ascii")
        return subprocess.check_output(
            [
                "ssh",
                "-F",
                "/dev/null",
                "-T",
                "-i",
                str(identity),
                "-o",
                "BatchMode=yes",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "ConnectTimeout=25",
                "-o",
                f"UserKnownHostsFile={hosts}",
                "wmzasrfeed@" + config["host"],
                command,
            ],
            stderr=subprocess.DEVNULL,
            timeout=1200,
        )


def publish(hub, dest, m, count, revision):
    parent = hub.find(m["parent_tag"])
    require(
        parent and not parent["draft"] and not parent["prerelease"], "missing parent"
    )
    tag = m["tag"]
    start, end = m["date_range"]["start"], m["date_range"]["end"]
    title = f"[ASR · 转写增量] {start} ~ {end}"
    top = Path(__file__).resolve().parents[1]
    warning = (
        (top / "README.md")
        .read_text(encoding="utf8")
        .split("> [!WARNING]", 1)[1]
        .split("\n\n", 1)[0]
    )
    warning = warning.replace(
        "](archive/", f"](https://github.com/{REPO}/blob/main/archive/"
    )
    link = f"https://github.com/{REPO}/releases/tag/"
    body = f"""> [!WARNING]{warning}

## 本批内容

按原视频发布日期统计，本批收录 {start} ~ {end} 的 {count} 条 B 站机器转写。每个分 P 单独计数。机器识别可能有误。

[ASR 基线]({link}{BASE}) · [上一批]({link}{m["parent_tag"]})

## 如何取用

文字包包含 TXT 与 SRT，JSON 包包含分段和逐词时间戳。将分包解压到同一目录，按视频标识查找。数据库仅登记本批成品。校验和见 SHA256SUMS.txt。"""
    title, body = release_text(title), release_text(body)
    expected = {
        f.name: dict(name=f.name, size=f.stat().st_size, sha256=sha(f.read_bytes()))
        for f in dest.iterdir()
    }
    release = hub.find(tag)
    if not release:
        require(
            not subprocess.check_output(
                [
                    "git",
                    "ls-remote",
                    "--tags",
                    f"https://github.com/{REPO}.git",
                    "refs/tags/" + tag,
                ]
            ),
            "tag occupied",
        )
        release = hub.create(tag, revision, title, body)
    require(
        release["name"] == title
        and release["body"].replace("\r\n", "\n").strip() == body.strip()
        and not release["prerelease"],
        "unrelated release",
    )
    rid = release["id"]

    def check(partial=False):
        present = {a["name"]: a for a in hub.assets(rid)}
        require(
            present.keys() <= expected.keys()
            and (partial or present.keys() == expected.keys()),
            "asset mismatch",
        )
        for name, asset in present.items():
            hub.verify(asset, expected[name])
        return present

    if release["draft"]:
        present = check(True)
        for name, spec in expected.items():
            if name not in present:
                hub.verify(hub.upload(rid, dest / name), spec)
        check()
        hub.publish(rid, tag, latest=False)
    published = hub.get(rid)
    require(
        not published["draft"]
        and not published["prerelease"]
        and published["tag_name"] == tag,
        "not published",
    )
    check()
    for a in hub.assets(rid):
        require(
            hub._readback(a["id"], a["size"]) == expected[a["name"]]["sha256"],
            "readback mismatch",
        )


def main():
    require(
        os.environ["GITHUB_REPOSITORY"].lower() == REPO
        and os.environ["GITHUB_REF"] == "refs/heads/main",
        "wrong ref",
    )
    keys = public_keys()
    print("ASR baseline verified", len(keys))
    packet = transfer("fetch")
    if packet == b"NO_BATCH\n":
        print("No ASR delivery")
        return
    with gzip.GzipFile(fileobj=io.BytesIO(packet)) as stream:
        data = stream.read(LIMIT + 1)
    require(len(data) <= LIMIT, "oversized batch")
    batch = json.loads(data)
    check_scope(batch["rows"], keys)
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "assets"
        manifest = build(batch, dest)
        print("Verified", manifest["tag"], len(batch["rows"]))
        if sys.argv[1] == "publish":
            publish(
                GitHub(REPO),
                dest,
                manifest,
                len(batch["rows"]),
                os.environ["GITHUB_SHA"],
            )
            require(transfer("ack " + sha(packet)) == b"OK\n", "no acknowledgement")


if __name__ == "__main__":
    main()
