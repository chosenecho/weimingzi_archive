"""Local Releases fixture. Run with python -B tests/mock_releases.py --root PATH."""
import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qs, unquote


REPO = "/chosenecho/weimingzi_archive"
API = "/repos" + REPO
DOWNLOAD = REPO + "/releases/download/"
CHUNK = 256 * 1024
UPLOAD = {"drop_upload", "lost_reply"}
DOWNLOAD_FAULTS = {"expire", "ignore_range", "bad_offset", "bad_total", "truncate", "corrupt"}


def _database(root):
    # Never use request parameters as filenames. Only reopen our own dedicated store.
    root = Path(os.path.abspath(root))
    if root.drive.startswith("\\\\"):
        raise ValueError("local directory required")
    for part in (*reversed(root.parents), root):
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("unsafe simulation directory")
    root.mkdir(parents=True, exist_ok=True)
    path = root / "simulation.sqlite3"
    journal = root / "simulation.sqlite3-journal"
    if any(p not in (path, journal) for p in root.iterdir()):
        raise ValueError("use an empty directory or an existing simulation")
    # A stopped process may leave a rollback journal. Only SQLite can replay
    # it safely. Never remove an unfamiliar file or follow a linked journal.
    if os.path.lexists(journal):
        info = journal.lstat()
        if (not path.exists() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("unsafe simulation journal")
        with journal.open("rb") as f:
            if f.read(8) not in (bytes(8), bytes.fromhex("d9d505f920a163d7"), b""):
                raise ValueError("unrecognized simulation journal")
    try:
        info = path.lstat()
    except FileNotFoundError:
        path.touch(exist_ok=False)
    else:
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("unsafe simulation file")
        with path.open("rb") as source:
            header = source.read(72)
            # SQLite stores the application_id at byte offset 68.
            if not header.startswith(b"SQLite format 3\x00") or header[68:] != b"WMZ1":
                raise ValueError("unrecognized simulation file")
        return sqlite3.connect(path, check_same_thread=False)

    db = sqlite3.connect(path, check_same_thread=False)
    db.executescript("""
        PRAGMA application_id = 0x574d5a31;
        CREATE TABLE releases (
            id INTEGER PRIMARY KEY, tag_name TEXT UNIQUE, target_commitish TEXT,
            draft INTEGER, body TEXT);
        CREATE TABLE assets (
            id INTEGER PRIMARY KEY, release_id INTEGER, name TEXT, size INTEGER,
            digest TEXT, UNIQUE(release_id, name));
        CREATE TABLE chunks (
            asset_id INTEGER, part INTEGER, data BLOB, PRIMARY KEY(asset_id, part)
        ) WITHOUT ROWID;
    """)
    return db


class Server(TCPServer):
    """Serve one request at a time, committing whole assets before acknowledging them."""

    def __init__(self, root: Path, page_size=3):
        if type(page_size) is not int or page_size < 1:
            raise ValueError("invalid page size")
        self.page_size = page_size
        self.no_digest = False
        self.events = []
        self.faults = {}
        self.links = {}
        super().__init__(("127.0.0.1", 0), _Handler)
        self.port = self.server_address[1]
        try:
            self.db = _database(root)
            self.db.row_factory = sqlite3.Row
        except Exception:
            self.server_close()
            raise

    def fault(self, kind, name):
        if kind == "normal":
            self.faults.pop(name, None)
        elif kind in UPLOAD | DOWNLOAD_FAULTS:
            self.faults[name] = kind
        else:
            raise ValueError("unknown fault")

    def __enter__(self):
        self.thread = threading.Thread(target=self.serve_forever, args=(0.03,), daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.shutdown()
        self.thread.join()
        self.server_close()
        self.db.close()


def _safe_name(value):
    return (isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,254}", value)
            and not value.endswith("."))


def _release(row):
    return dict(row, draft=bool(row["draft"]))


class _Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        pass

    def _headers(self, status, size, content_type, **headers):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()

    def _json(self, status, data, **headers):
        payload = json.dumps(data).encode("utf-8")
        self._headers(status, len(payload), "application/json", **headers)
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _error(self, status, **headers):
        self._json(status, {"message": self.responses[status][0]}, **headers)

    def _event(self, name, status):
        self.server.events.append(dict(method=self.command, name=name, status=status,
                                       range=self.headers.get("Range")))

    def _handle(self):
        if (self.headers.get_all("Host") != [f"127.0.0.1:{self.server.port}"]
                or any(h in self.headers for h in ("Authorization", "Proxy-Authorization", "Cookie",
                                                   "X-GitHub-Token", "X-Api-Key"))):
            return self._error(403)
        if (not self.path.startswith("/") or "#" in self.path or "Transfer-Encoding" in self.headers
                or len(self.headers.get_all("Content-Length", [])) > 1):
            return self._error(400)
        self.db = self.server.db
        try:
            path, _, query = self.path.partition("?")
            self.query = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=2)
            if any(len(values) != 1 for values in self.query.values()):
                return self._error(400)
            length = self.headers.get("Content-Length", "0")
            if not re.fullmatch(r"[0-9]+", length):
                return self._error(400)
            self.length = int(length)
            if self.length > 2**31:
                return self._error(413)
            self._route(unquote(path, errors="strict"))
        except (ValueError, RecursionError):
            self._error(400)
        except (ConnectionError, TimeoutError):
            pass

    do_GET = do_POST = do_PATCH = do_DELETE = do_PUT = do_HEAD = _handle

    def _route(self, path):
        if self.command not in ("GET", "POST", "PATCH"):
            return self._error(405)
        if self.command == "GET" and not self.query:
            if path == "/archive-simulation":
                return self._json(200, {"simulation": "weimingzi.archive/1"})
            if path.startswith(DOWNLOAD):
                return self._redirect(path[len(DOWNLOAD):])
            if path.startswith("/signed/"):
                asset = self.server.links.pop(path, None)
                if asset is None:
                    return self._error(403)
                return self._download(asset, anonymous=True)
            if path.startswith(API + "/git/ref/tags/"):
                tag = path[len(API + "/git/ref/tags/"):]
                row = self.db.execute("SELECT target_commitish FROM releases WHERE tag_name=? AND draft=0",
                                      (tag,)).fetchone()
                return self._json(200, {"object": {"sha": row[0]}}) if row else self._error(404)
            match = re.fullmatch(API + r"/releases/assets/([0-9]{1,18})", path)
            if match:
                asset = self.db.execute("SELECT * FROM assets WHERE id=?", (match[1],)).fetchone()
                return self._download(asset) if asset else self._error(404)

        if path == API + "/releases":
            if self.command == "GET":
                return self._list()
            if self.command == "POST" and not self.query:
                return self._create()
        match = re.fullmatch(API + r"/releases/([0-9]{1,18})(/assets)?", path)
        if not match:
            return self._error(404)
        release = self.db.execute("SELECT * FROM releases WHERE id=?", (match[1],)).fetchone()
        if not release:
            return self._error(404)
        if match[2]:
            if self.command == "GET":
                return self._list(release["id"])
            if self.command == "POST" and set(self.query) == {"name"}:
                return self._upload(release, self.query["name"][0])
        elif self.command == "PATCH" and not self.query:
            data = self._body()
            if set(data) != {"draft"} or data["draft"] is not False:
                return self._error(422)
            with self.db:
                self.db.execute("UPDATE releases SET draft=0 WHERE id=?", (release["id"],))
            return self._json(200, dict(release, draft=False))
        self._error(405)

    def _body(self):
        if self.length > 65536:
            raise ValueError("oversized body")
        data = json.loads(self.rfile.read(self.length))
        if not isinstance(data, dict):
            raise ValueError("expected object")
        return data

    def _create(self):
        data = self._body()
        if (set(data) != {"tag_name", "target_commitish", "body", "draft"}
                or data["draft"] is not True or not _safe_name(data["tag_name"])
                or not all(isinstance(data[k], str) for k in ("target_commitish", "body"))):
            return self._error(422)
        try:
            with self.db:
                cur = self.db.execute("INSERT INTO releases(tag_name,target_commitish,draft,body) "
                                      "VALUES(:tag_name,:target_commitish,1,:body)", data)
        except sqlite3.IntegrityError:
            return self._error(422)
        self._json(201, dict(data, id=cur.lastrowid))

    def _asset(self, row):
        return dict(id=row["id"], name=row["name"], size=row["size"], state="uploaded",
                    digest=None if self.server.no_digest else row["digest"])

    def _list(self, rid=None):
        if not self.query.keys() <= {"page", "per_page"}:
            return self._error(400)
        page = int(self.query.get("page", ["1"])[0])
        size = min(int(self.query.get("per_page", ["30"])[0]), self.server.page_size, 100)
        if not 1 <= page <= 2**31 or size < 1:
            return self._error(400)
        offset = (page - 1) * size
        if rid is None:
            rows = self.db.execute("SELECT * FROM releases ORDER BY id DESC LIMIT ? OFFSET ?", (size, offset))
            return self._json(200, [_release(row) for row in rows])
        rows = self.db.execute("SELECT * FROM assets WHERE release_id=? ORDER BY id LIMIT ? OFFSET ?",
                               (rid, size, offset))
        self._json(200, [self._asset(row) for row in rows])

    def _upload(self, release, name):
        if not _safe_name(name) or "Content-Length" not in self.headers:
            return self._error(422)
        if not release["draft"]:
            self._event(name, 409)
            return self._error(409)
        fault = self.server.faults.get(name)
        if fault in UPLOAD:
            self.server.faults.pop(name)
        limit = self.length // 2 if fault == "drop_upload" else self.length
        digest = hashlib.sha256()
        try:
            with self.db:
                aid = self.db.execute("INSERT INTO assets(release_id,name,size) VALUES(?,?,?)",
                                      (release["id"], name, self.length)).lastrowid
                for offset in range(0, limit, CHUNK):
                    count = min(limit - offset, CHUNK)
                    block = self.rfile.read(count)
                    if len(block) != count:
                        raise ConnectionError("incomplete upload")
                    self.db.execute("INSERT INTO chunks VALUES(?,?,?)", (aid, offset // CHUNK, block))
                    digest.update(block)
                if fault == "drop_upload":
                    raise ConnectionError("simulated interruption")
                self.db.execute("UPDATE assets SET digest=? WHERE id=?", ("sha256:" + digest.hexdigest(), aid))
        except sqlite3.IntegrityError:
            self._event(name, 422)
            return self._error(422)
        except (ConnectionError, TimeoutError):
            self._event(name, 0)
            return
        if fault == "lost_reply":
            self._event(name, 0)
            return
        self._event(name, 201)
        self._json(201, self._asset(self.db.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone()))

    def _redirect(self, suffix):
        tag, _, name = suffix.partition("/")
        asset = self.db.execute(
            "SELECT a.* FROM assets a JOIN releases r ON a.release_id=r.id "
            "WHERE r.tag_name=? AND r.draft=0 AND a.name=?", (tag, name)).fetchone()
        if not asset:
            return self._error(404)
        path = "/signed/" + secrets.token_urlsafe(24)
        self.server.links[path] = asset
        self._event(name, 302)
        self._headers(302, 0, "application/octet-stream",
                      Location=f"http://127.0.0.1:{self.server.port}{path}")

    def _download(self, asset, anonymous=False):
        name, size = asset["name"], asset["size"]
        fault = self.server.faults.get(name)
        if fault in DOWNLOAD_FAULTS and (anonymous or fault != "expire"):
            self.server.faults.pop(name)
            if fault == "expire":
                self._event(name, 403)
                return self._error(403)
        start, end = 0, size - 1
        status = 200
        headers = {}
        if "Range" in self.headers and fault != "ignore_range":
            match = re.fullmatch(r"bytes=([0-9]{1,19})-([0-9]{0,19})", self.headers["Range"])
            if match:
                start = int(match[1])
                if match[2]:
                    end = min(int(match[2]), end)
            if not match or start > end or len(self.headers.get_all("Range")) != 1:
                self._event(name, 416)
                return self._error(416, Content_Range=f"bytes */{size}")
            status = 206
            offset = start + (fault == "bad_offset")
            total = size + (fault == "bad_total")
            headers["Content_Range"] = f"bytes {offset}-{end}/{total}"
        self._event(name, status)
        self._headers(status, end - start + 1, "application/octet-stream", Accept_Ranges="bytes", **headers)
        if fault == "truncate" and status == 206:
            end -= 1
        if end < start:
            return
        rows = self.db.execute("SELECT part,data FROM chunks WHERE asset_id=? AND part BETWEEN ? AND ? "
                               "ORDER BY part", (asset["id"], start // CHUNK, end // CHUNK))
        for part, data in rows:
            base = part * CHUNK
            block = data[max(start - base, 0):end - base + 1]
            if fault == "corrupt":
                block = bytes([block[0] ^ 1]) + block[1:]
                fault = None
            self.wfile.write(block)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    with Server(parser.parse_args().root) as server:
        print(server.port, flush=True)
        try:
            # A bounded wait lets Windows Python 3.10 process Ctrl+C.
            while server.thread.is_alive():
                time.sleep(0.25)
        except KeyboardInterrupt:
            pass
