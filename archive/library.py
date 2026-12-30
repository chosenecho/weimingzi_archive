"""Two tables of holdings, plus file identity to skip repeat reading. No release state."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import json
import sqlite3

from filing import classify, Metadata, MEDIA_ROLES, TARGETS, token
import storage as fs
from storage import require

SCHEMA = """
CREATE TABLE works (
    platform TEXT NOT NULL, target_id TEXT NOT NULL, kind TEXT NOT NULL, code TEXT NOT NULL,
    title TEXT NOT NULL, published TEXT NOT NULL, aid TEXT NOT NULL,
    PRIMARY KEY (platform,target_id,kind,code),
    CHECK ((platform='bilibili' AND target_id='bili_23191782')
        OR (platform='youtube' AND target_id='yt_wujixuanshi'))
) WITHOUT ROWID;
CREATE INDEX aid_lookup ON works(platform,target_id,aid) WHERE aid<>'';
CREATE TABLE files (
    platform TEXT NOT NULL, target_id TEXT NOT NULL, source_path TEXT NOT NULL,
    kind TEXT NOT NULL, code TEXT NOT NULL, part TEXT NOT NULL, role TEXT NOT NULL,
    language TEXT NOT NULL, stored_path TEXT NOT NULL UNIQUE, folded TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL CHECK (size>=0), sha256 TEXT NOT NULL CHECK(length(sha256)=64),
    storage TEXT NOT NULL CHECK(storage IN ('copy','link')),
    source_stamp TEXT NOT NULL, stored_stamp TEXT NOT NULL, warning TEXT NOT NULL,
    current INTEGER NOT NULL CHECK(current IN (0,1)),
    PRIMARY KEY(platform,target_id,source_path,sha256),
    FOREIGN KEY(platform,target_id,kind,code) REFERENCES works(platform,target_id,kind,code)
);
CREATE UNIQUE INDEX current_file ON files(platform,target_id,source_path) WHERE current=1;
CREATE INDEX work_files ON files(platform,target_id,kind,code,part);
CREATE INDEX files_by_role ON files(role);
CREATE VIEW inventory AS
SELECT f.platform, f.target_id, f.kind, f.code, w.title, w.published, f.part, f.role,
       f.language, f.source_path, f.stored_path, f.size, f.sha256, f.storage, f.warning
FROM files f JOIN works w USING(platform,target_id,kind,code) WHERE f.current=1;
PRAGMA user_version=1;
"""
DATABASE = "catalog.sqlite"


@contextmanager
def connect(folder, *, create=False):
    dbfile = fs.inside(folder, DATABASE)
    for suffix in ("-journal", "-wal", "-shm"):
        side = fs.inside(folder, DATABASE + suffix)
        if side.exists():
            require(side.stat().st_nlink == 1, "数据库临时文件不可共享")
    if dbfile.exists():
        require(dbfile.is_file() and dbfile.stat().st_nlink == 1, "数据库文件不可共享")
    else:
        require(create, "馆藏目录没有 catalog.sqlite")
        require(not any(x for x in folder.iterdir() if x.name != ".writer"), "新馆藏须使用独立空目录")
    # A cold USB drive can take longer than SQLite's default five seconds to read the catalog.
    db = sqlite3.connect(dbfile.as_uri() + ("?mode=rwc" if create else "?mode=ro"),
                         uri=True, timeout=120)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if create and version == 0 and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "COMMIT;")
        else:
            require(version == 1, "目录结构不匹配")
        yield db
    finally:
        db.close()


def stamp(value):
    return json.dumps(value, separators=(",", ":"))


def _current(db, platform, target, rel):
    return db.execute("SELECT * FROM files WHERE platform=? AND target_id=? AND source_path=? AND current=1",
                      (platform, target, rel)).fetchone()


def _work(db, platform, target, entry):
    db.execute("""INSERT INTO works VALUES(?,?,?,?,?,?,?) ON CONFLICT(platform,target_id,kind,code)
               DO UPDATE SET title=coalesce(nullif(excluded.title,''),title),
                             published=coalesce(nullif(excluded.published,''),published),
                             aid=coalesce(nullif(excluded.aid,''),aid)
               WHERE (excluded.title<>'' AND excluded.title<>title)
                  OR (excluded.published<>'' AND excluded.published<>published)
                  OR (excluded.aid<>'' AND excluded.aid<>aid)""",
               (platform, target, entry.kind, entry.code, entry.name, entry.published, entry.aid))


def _register(db, folder, source, rel, entry, state, sha, linked, warning):
    platform, target, path = fs.key_parts(rel)
    slot = entry.relative(platform, target, path.rsplit("/", 1)[-1])
    old = db.execute("SELECT 1 FROM files WHERE folded=?", (fs.folded(slot),)).fetchone()
    if old:
        # Two source paths can share a basename. Never overwrite either original.
        base, leaf = slot.rsplit("/", 1)
        slot = f"{base}/同名/{token(rel + '/' + sha)}/{leaf}"
    require(not db.execute("SELECT 1 FROM files WHERE folded=?", (fs.folded(slot),)).fetchone(),
            "馆藏位置冲突")
    dest = fs.inside(folder, slot)
    if dest.exists():
        # An interrupted transaction can leave a file here. Report it, never delete it.
        require(fs.matches(dest, state[2], sha), "存在未登记且内容不同的文件，已保留")
        require((linked and dest.samefile(source)) or (not linked and dest.stat().st_nlink == 1),
                "已有未登记文件的存储方式不匹配")
        action = "recovered"
    else:
        fs.materialize(source, dest, state[2], sha, link=linked)
        action = "linked" if linked else "copied"
    require(fs.identity(source) == state, "入档期间来源变化，文件待核对")
    _work(db, platform, target, entry)
    db.execute("UPDATE files SET current=0 WHERE platform=? AND target_id=? AND source_path=? AND current=1",
               (platform, target, path))
    # A distributed catalog can also name each file's ZIP in an optional asset column.
    db.execute("""INSERT INTO files(platform,target_id,source_path,kind,code,part,role,language,
                   stored_path,folded,size,sha256,storage,source_stamp,stored_stamp,warning,current)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
               (platform, target, path, entry.kind, entry.code, entry.part, entry.role,
                entry.language, slot, fs.folded(slot), state[2], sha, "link" if linked else "copy",
                stamp(state), stamp(fs.identity(dest)), warning))
    return action


def receive(downloads, library, *, selected=None, link_media=False, rehash=False,
            verified=None, progress=None):
    """Accept only submitted files. verified is an internal cache of exact file identities and hashes."""
    src, folder = fs.root_path(downloads), fs.root_path(library)
    fs.separate(src, folder)
    require(src.is_dir(), "交付目录不存在")
    states, skipped = fs.inventory(src, selected)
    folder.mkdir(parents=True, exist_ok=True)
    with fs.single_writer(folder), connect(folder, create=True) as db:
        metadata = {}
        for platform, target in TARGETS.items():
            def resolve(name, platform=platform, target=target):
                key = f"{platform}/{target}/{name}"
                if key in states:
                    return src / key
                row = _current(db, platform, target, name)
                if row:
                    if name.endswith(".info.json") and row["kind"] == "video":
                        suffix = "_" + row["part"].lower() if row["part"] else ""
                        return {"id": row["code"] + suffix}
                    dest = fs.inside(folder, row["stored_path"])
                    require(fs.matches(dest, row["size"], row["sha256"]), "伴随元数据已损坏")
                    return dest
            metadata[platform] = Metadata(resolve)

        def owner(aid):
            rows = db.execute("""SELECT code FROM works WHERE platform='bilibili'
                AND target_id='bili_23191782' AND kind='video' AND aid=? AND aid<>'' LIMIT 2""",
                              (aid,)).fetchall()
            return rows[0][0] if len(rows) == 1 else None

        # Media descriptions precede independent comments for explicit aid ownership.
        keys = sorted(states, key=lambda k: (not k.endswith(".info.json"), k))
        counts = Counter()
        for start in range(0, len(keys), 128):
            with db:
                for key in keys[start:start+128]:
                    platform, target, rel = fs.key_parts(key)
                    state = states[key]
                    source = src / key
                    old = _current(db, platform, target, rel)
                    if old:
                        dest = fs.inside(folder, old["stored_path"])
                        current = fs.identity(dest)
                        if stamp(current) != old["stored_stamp"] or rehash:
                            require(fs.matches(dest, old["size"], old["sha256"]),
                                    "已有馆藏字节变化，停止覆盖并保留现场")
                            if stamp(current) != old["stored_stamp"]:
                                db.execute("UPDATE files SET stored_stamp=? WHERE stored_path=?",
                                           (stamp(current), old["stored_path"]))
                        if not rehash and old["source_stamp"] == stamp(state):
                            counts["reused"] += 1
                            continue
                    entry = classify(platform, rel, metadata[platform], owner)
                    linked = link_media and entry.role in MEDIA_ROLES
                    cached = (verified or {}).get(key)
                    if linked and cached and tuple(cached["identity"]) == state and not rehash:
                        sha = cached["sha256"]
                        counts["receipt_hits"] += 1
                    else:
                        sha = fs.digest(source)
                    require(fs.identity(source) == state, "读取期间来源变化")
                    conflict = db.execute("""SELECT stored_path,kind,code FROM files WHERE platform=? AND target_id=?
                        AND source_path=? AND sha256=?""", (platform, target, rel, sha)).fetchone()
                    if conflict:
                        require(fs.matches(fs.inside(folder, conflict[0]), state[2], sha), "已登记文件校验失败")
                        if (entry.kind, entry.code) == (conflict["kind"], conflict["code"]):
                            _work(db, platform, target, entry)
                        if old and old["sha256"] != sha:
                            db.execute("UPDATE files SET current=0 WHERE stored_path=?", (old["stored_path"],))
                        db.execute("UPDATE files SET current=1,source_stamp=? WHERE stored_path=?",
                                   (stamp(state), conflict[0]))
                        counts["reused"] += 1
                        continue
                    warning = "invalid_metadata" if rel in metadata[platform].invalid else entry.warning
                    action = _register(db, folder, source, key, entry, state, sha, linked, warning)
                    counts[action] += 1
                    if old:
                        counts["same_path_changed"] += 1
                    if warning:
                        counts["warnings"] += 1
            if progress:
                progress(min(len(keys), start+128), len(keys))
        return dict(offered=len(keys), **counts, skipped=skipped)


def rows(db, *, platform=None, kind=None, code=None, part=None, role=None, retained=False):
    criteria = dict(platform=platform, kind=kind, code=code, part=part, role=role)
    terms = [f"{key}=?" for key, v in criteria.items() if v]
    if not retained:
        terms.append("current=1")
    sql = "SELECT * FROM files" + (" WHERE " + " AND ".join(terms) if terms else "")
    # Finish the statement before touching the actual files. A media read can last hours.
    return db.execute(sql + " ORDER BY platform,target_id,source_path",
                      [v for v in criteria.values() if v]).fetchall()


def summary(library):
    works, seen = Counter(), set()
    roles, storage, warnings = Counter(), Counter(), Counter()
    count = size = retained = 0
    with connect(fs.root_path(library)) as db:
        # A single consistent scan, without repeated joins and sorting on a slow disk.
        for row in db.execute("""SELECT platform,target_id,kind,code,role,storage,warning,size,current
                                 FROM files"""):
            if not row["current"]:
                retained += 1
                continue
            count += 1
            size += row["size"]
            if row[:4] not in seen:
                seen.add(row[:4])
                works[row["kind"]] += 1
            roles[row["role"]] += 1
            storage[row["storage"]] += 1
            if row["warning"]:
                warnings[row["warning"]] += 1
    return dict(files=count, bytes=size, works=dict(works), roles=dict(roles), storage=dict(storage),
                retained=retained, warnings=dict(warnings))


def _coordinates(folder, row):
    key = "/".join((row["platform"], row["target_id"], row["source_path"]))
    fs.key_parts(key)
    parts = fs.relative(row["stored_path"])
    require(parts[:3] == ["馆藏", row["platform"], row["target_id"]], "目录行与馆藏主体不符")
    return key, fs.inside(folder, row["stored_path"])


def verify(library, *, progress=None, **filters):
    folder = fs.root_path(library)
    bad, extra, seen = [], [], set()
    count = total = 0
    with connect(folder) as db:
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                and not db.execute("PRAGMA foreign_key_check").fetchone(), "目录数据库校验失败")
        for row in rows(db, retained=True, **filters):
            key, path = _coordinates(folder, row)
            seen.add(row["stored_path"])
            try:
                ok = fs.matches(path, row["size"], row["sha256"])
            except (OSError, ValueError):
                ok = False
            if ok:
                count += 1
                total += row["size"]
            else:
                bad.append(row["stored_path"])
            if progress and len(seen) % 128 == 0:
                progress(len(seen), None)
        if any(filters.values()):
            require(seen, "没有匹配的馆藏文件")
        else:
            tree = fs.inside(folder, "馆藏")
            stack = [tree] if tree.is_dir() else []
            while stack:
                for p in stack.pop().iterdir():
                    fs.plain(p)
                    if p.is_dir():
                        stack.append(p)
                    elif p.relative_to(folder).as_posix() not in seen:
                        extra.append(p.relative_to(folder).as_posix())
    return dict(verified=count, bytes=total, damaged=bad, unregistered=sorted(extra))


def restore(library, output, *, link_media=False, progress=None, **filters):
    """Recreate the current delivery paths without consulting the source or a release."""
    folder, out = fs.root_path(library), fs.root_path(output)
    fs.separate(folder, out)
    count = Counter()
    with connect(folder) as db:
        for row in rows(db, **filters):
            key, path = _coordinates(folder, row)
            dest = fs.inside(out, key)
            if dest.exists():
                require(fs.matches(dest, row["size"], row["sha256"]), "恢复位置存在不同内容，已保留")
                count["reused"] += 1
            else:
                link = link_media and row["role"] in MEDIA_ROLES
                if link:
                    require(fs.matches(path, row["size"], row["sha256"]), "硬链接前馆藏校验失败")
                fs.materialize(path, dest, row["size"], row["sha256"], link=link)
                count["linked" if link else "copied"] += 1
            count["bytes"] += row["size"]
            count["files"] += 1
            if progress and count["files"] % 128 == 0:
                progress(count["files"], None)
    require(count["files"], "没有匹配的馆藏文件")
    return dict(count)
