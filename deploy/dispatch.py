"""Dispatch only sealed packets. GitHub receives no data via this API."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.request import Request, urlopen

BASE = "https://api.github.com/repos/chosenecho/weimingzi_archive/actions/"
STATE = Path("/var/lib/wmz-dispatch")
TOKEN = Path("/etc/wmz-dispatch/token")
LIVE = Path("/var/lib/wmz-release/.state/live")
PACKETS = {
    "archive": LIVE / "public.tar.gz",
    "asr": Path("/var/lib/wmz-asr-feed/packet.gz"),
}


def api(endpoint, data=None):
    if TOKEN.stat().st_mode & 0o077:
        raise PermissionError("Insecure dispatch credential permissions")
    key = TOKEN.read_text().strip()
    if not key.startswith("github_pat_"):
        raise ValueError("Expected fine-grained Actions token")
    req = Request(
        BASE + endpoint,
        data=json.dumps(data).encode() if data else None,
        headers={
            "Authorization": "Bearer " + key,
            "User-Agent": "wmz-dispatch",
            "X-GitHub-Api-Version": "2026-03-10",
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json",
        },
    )
    with urlopen(req, timeout=30) as reply:
        return json.loads(reply.read() or b"{}")


def dispatch(kind, test=False):
    result = api(
        f"workflows/{kind}-delta.yml/dispatches",
        {"ref": "main", "inputs": {"verify_only": test, "draft_test": test}},
    )
    run = int(result.get("workflow_run_id", 0))
    print(kind, "draft-test" if test else "dispatched", run, flush=True)
    return run


def acknowledge(kind, packet, digest):
    if kind == "archive":
        subprocess.run(
            [
                "/usr/bin/python3",
                "-B",
                "/opt/wmz-release/delta.py",
                "/var/lib/wmz-collector/downloads",
                LIVE,
                "--ack-only",
            ],
            check=True,
            timeout=300,
        )
    elif (packet.parent / "receipts" / digest).is_file():
        subprocess.run(
            [
                "/opt/wmz-asr/upstream/.venv/bin/python",
                "-B",
                "/opt/wmz-asr/worker.py",
                "--ack-only",
            ],
            cwd="/opt/wmz-asr",
            check=True,
            timeout=300,
        )


def tick(kind):
    packet = PACKETS[kind]
    marker = STATE / (kind + ".json")
    if not packet.exists():
        marker.unlink(missing_ok=True)
        print(kind, "empty")
        return
    if packet.is_symlink() or not packet.is_file() or not packet.stat().st_size:
        raise ValueError("Invalid sealed packet")
    digest = hashlib.sha256()
    with packet.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    key = digest.hexdigest()
    previous = json.loads(marker.read_bytes()) if marker.exists() else {}
    received = kind == "asr" and (packet.parent / "receipts" / key).is_file()
    if received or previous.get("digest") == key:
        prior = packet.stat()
        acknowledge(kind, packet, key)
        if not packet.exists():
            marker.unlink(missing_ok=True)
            print(kind, "confirmed")
            return
        if not os.path.samestat(prior, packet.stat()):
            marker.unlink(missing_ok=True)
            return tick(kind)
        if received:
            raise RuntimeError("Receipt not applied")
        age = time.time() - previous["sent"]
        if age < 900:
            print(kind, "waiting", previous["run"])
            return
        if previous["run"] and age < 7200:
            run = api("runs/" + str(previous["run"]))
            if run["status"] != "completed":
                print(kind, "in progress", previous["run"])
                return
    run = dispatch(kind)
    tmp = marker.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(digest=key, run=run, sent=time.time())))
    tmp.replace(marker)


def main():
    import fcntl

    parser = argparse.ArgumentParser()
    parser.add_argument("--draft-test", choices=PACKETS)
    args = parser.parse_args()
    os.umask(0o077)
    with (STATE / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.draft_test:
            dispatch(args.draft_test, True)
            return
        failed = False
        for kind in PACKETS:
            try:
                tick(kind)
            except Exception as exc:
                print(kind, type(exc).__name__, getattr(exc, "code", ""), flush=True)
                failed = True
        if failed:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
