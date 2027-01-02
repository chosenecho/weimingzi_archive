from pathlib import Path
import os, sys, json, sqlite3, datetime as dt, subprocess, shutil, tempfile, fcntl, gzip, grp

from asr_delta import BASE, GROUP, LIMIT, validate, encode, sha, build
from storage import identity, matches, materialize, require

root = Path(__file__).resolve().parent
home = Path("/var/lib/wmz-asr")
feed = Path("/var/lib/wmz-asr-feed")
packet = feed / "packet.gz"


def source(*args):
    return subprocess.run(
        [root / "biliyt/.venv/bin/python", root / "source.py", *args],
        cwd=root,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("ASR_")},
            "PYTHONPATH": str(root / "biliyt/src"),
        },
        timeout=4200,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode


def transcribe(inputs):
    # Pipeline owns the library, recovery, media clock and every output byte.
    source_name = (inputs / ".source").read_text(encoding="utf8")
    media = inputs / source_name
    require(
        media.parent == inputs and media.is_file() and not media.is_symlink(),
        "bad source",
    )
    library = inputs / "library"
    pipeline = root / "upstream"
    env = dict(os.environ, HOME=str(home))
    subprocess.run(
        [
            sys.executable,
            "-B",
            pipeline / "asr_cli.py",
            media,
            "-o",
            library,
            "--endpoint",
            "modal",
        ],
        cwd=pipeline,
        env=env,
        check=True,
        timeout=40000,
    )
    sys.path.insert(0, str(pipeline))
    try:
        from asr_delivery import read_single

        return read_single(library, media)
    finally:
        sys.path.pop(0)


def handle(db, job):
    item, pub, title, seconds, _, _ = job
    require(
        not db.execute(
            "select 1 from baseline where g=? and item=?", (GROUP, item)
        ).fetchone(),
        "already delivered",
    )
    require(shutil.disk_usage(home).free > 4 * 1024**3, "low disk")
    inputs = home / "inputs" / item
    dest = home / "completed" / item
    if not dest.exists():
        if not (inputs / ".source").exists():
            require(source(item) == 0, "acquire")
        files = transcribe(inputs)
        meta = dict(
            item=item,
            pub=pub,
            title=title,
            duration_sec=seconds,
            sha256={name: sha(data) for name, data in files.items()},
        )
        with tempfile.TemporaryDirectory(dir=home / "tmp") as tmp:
            folder = Path(tmp) / item
            folder.mkdir()
            for name, data in files.items():
                require(
                    Path(name).name == name and name != "delivery.json", "bad filename"
                )
                (folder / name).write_bytes(data)
            (folder / "delivery.json").write_bytes(
                encode(dict(meta, digest=sha(encode(meta))))
            )
            folder.rename(dest)
    read_row(item)
    with db:
        db.execute("update queue set phase='ready',error=null where item=?", (item,))
    print("ready", item, flush=True)


def read_row(item):
    dest = home / "completed" / item
    meta = json.loads((dest / "delivery.json").read_bytes())
    digest = meta.pop("digest")
    require(item == meta["item"] and sha(encode(meta)) == digest, "delivery mismatch")
    files = {}
    for path in dest.iterdir():
        require(path.is_file() and not path.is_symlink(), "unexpected file")
        if path.name != "delivery.json":
            files[path.name] = path.read_bytes().decode("utf8")
    row = dict(meta, files=files)
    validate(row)
    return row


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def seal(db, *, weekly=False):
    if packet.exists():
        original = identity(packet)
        raw = packet.read_bytes()
        digest = sha(raw)
        receipt = feed / "receipts" / digest
        if not receipt.is_file():
            return
        batch = json.loads(gzip.decompress(raw))
        with db:
            db.execute(
                "insert or ignore into releases values(?,?,?)",
                (batch["sequence"], batch["tag"], digest),
            )
            require(
                db.execute(
                    "select digest from releases where seq=?", (batch["sequence"],)
                ).fetchone()[0]
                == digest,
                "receipt mismatch",
            )
            # systemd mounts feed and home separately. Keep the packet until
            # both the verified copy and the database commit are durable.
            sealed = home / "sealed" / (digest + ".gz")
            if not sealed.exists():
                materialize(packet, sealed, len(raw), digest)
            require(matches(sealed, len(raw), digest), "sealed packet mismatch")
            sync_directory(sealed.parent)
            for r in batch["rows"]:
                db.execute(
                    "update queue set phase='published' where item=? and phase='ready'",
                    (r["item"],),
                )
        require(identity(packet) == original, "packet changed during confirmation")
        packet.unlink()
        sync_directory(feed)
        print("confirmed", batch["tag"])
    if not weekly:
        return
    rows = []
    total = 0
    for (item,) in db.execute(
        "select item from queue where phase='ready' order by pub,item"
    ):
        row = read_row(item)
        require(
            row["pub"]
            >= dt.datetime.fromtimestamp(
                int(db.execute("select v from meta where k='since'").fetchone()[0]),
                dt.timezone(dt.timedelta(hours=8)),
            )
            .date()
            .isoformat(),
            "prior input",
        )
        total += len(encode(row))
        require(total <= LIMIT, "weekly batch exceeds delivery limit")
        rows.append(row)
    if not rows:
        return
    seq, parent = db.execute(
        "select seq,tag from releases order by seq desc limit 1"
    ).fetchone() or (0, BASE)
    stem = (
        "asr-delta-"
        + rows[0]["pub"].replace("-", ".")
        + "-"
        + rows[-1]["pub"].replace("-", ".")
    )
    tag = stem
    number = 1
    while db.execute("select 1 from releases where tag=?", (tag,)).fetchone():
        number += 1
        tag = stem + "-r" + str(number)
    batch = dict(
        tag=tag,
        parent=parent,
        sequence=seq + 1,
        rows=rows,
        created=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    with tempfile.TemporaryDirectory(dir=home / "tmp") as tmp:
        build(batch, Path(tmp) / "verify")
    temp = feed / ".next"
    temp.write_bytes(gzip.compress(encode(batch), mtime=0))
    os.chown(temp, 0, grp.getgrnam("wmzasrfeed").gr_gid)
    temp.chmod(0o640)
    temp.replace(packet)
    print("sealed", tag, len(rows), flush=True)


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    require(args in ([], ["--weekly"], ["--ack-only"], ["--seal"]), "unknown worker mode")
    # Daily work commits ready only after the immutable delivery is complete.
    # Take a snapshot of ready rows without waiting for ongoing inference.
    lock = (home / (".delivery.lock" if args else ".lock")).open("a")
    fcntl.flock(lock, fcntl.LOCK_EX if args else fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = sqlite3.connect(home / "jobs.sqlite")
    db.execute(
        "create table if not exists releases(seq integer primary key,tag text unique,digest text unique)"
    )
    require(
        db.execute("select count(*) from baseline").fetchone()[0] == 2090, "baseline"
    )
    if args:
        # Older dispatchers use --seal for receipts. Never create a packet on ACK.
        seal(db, weekly=args == ["--weekly"])
        return
    errors = source() != 0
    count = 0
    for job in db.execute(
        "select * from queue where phase='new' order by pub,item"
    ).fetchall():
        try:
            handle(db, job)
            count += 1
        except Exception as exc:
            reason = type(exc).__name__
            if str(exc) in ("acquire", "low disk"):
                reason = str(exc)
            print("unresolved", job[0], reason, flush=True)
            with db:
                db.execute(
                    "update queue set error=?,phase=? where item=?",
                    (
                        reason,
                        "new",
                        job[0],
                    ),
                )
            errors = True
            if getattr(exc, "status", 0) in (401, 403):
                break
    print(
        "finished",
        count,
        "new, errors",
        int(errors),
        "pending packet",
        int(packet.exists()),
        flush=True,
    )
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
