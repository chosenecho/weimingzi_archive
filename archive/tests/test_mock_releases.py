"""Exercise the release fixture only over loopback, with disposable synthetic data."""
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import loopback
from mock_releases import CHUNK, Server


API = "/repos/chosenecho/weimingzi_archive"
RELEASES = API + "/releases"
TAG = "archive-base-2026.12.28"
NAME = "audio-0001.tar"
PUBLIC = loopback.download_path(TAG, NAME)
REF = API + "/git/ref/tags/" + TAG
DRAFT = dict(tag_name=TAG, target_commitish="a" * 40, draft=True, body="plan")


class MockReleases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "service"
        self.source = Path(tmp.name) / "data"
        self.source.write_bytes(b"fixture")

    def raw(self, server, method, path, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            conn.request(method, path, headers=headers)
            with conn.getresponse() as response:
                return response.status, response.headers, response.read()
        finally:
            conn.close()

    def status(self, status, fn, *args):
        with self.assertRaises(loopback.StatusError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.status, status)

    def test_persistence_visibility_and_tag(self):
        with Server(self.root) as server:
            c = loopback.Client(server.port)
            self.assertEqual(c.json("GET", "/archive-simulation"), {"simulation": "weimingzi.archive/1"})
            release = c.json("POST", RELEASES, DRAFT)
            rid = release["id"]
            self.assertEqual(release, dict(DRAFT, id=rid))
            asset = c.upload(rid, NAME, self.source)
            self.assertEqual(asset, dict(id=asset["id"], name=NAME, state="uploaded", size=7,
                                         digest="sha256:" + hashlib.sha256(b"fixture").hexdigest()))
            self.status(404, c.json, "GET", REF)
            self.status(404, c.json, "GET", PUBLIC)
            with c.open(f"{RELEASES}/assets/{asset['id']}") as response:
                self.assertEqual(response.read(), b"fixture")
            self.status(422, c.json, "POST", RELEASES, dict(DRAFT, body="other"))
            self.source.write_bytes(b"changed")
            self.status(422, c.upload, rid, NAME, self.source)

        path = f"{RELEASES}/{rid}"
        with Server(self.root) as server:
            c = loopback.Client(server.port)
            self.assertEqual(c.json("GET", RELEASES), [release])
            server.no_digest = True
            self.assertEqual(c.json("GET", path + "/assets"), [dict(asset, digest=None)])
            server.no_digest = False
            self.assertEqual(c.json("GET", path + "/assets"), [asset])
            public = c.json("PATCH", path, {"draft": False})
            self.assertEqual(public, dict(release, draft=False))
            self.status(422, c.json, "PATCH", path, {"draft": True})
            self.status(409, c.upload, rid, "new.tar", self.source)

        with Server(self.root) as server:
            c = loopback.Client(server.port)
            self.assertEqual(c.json("GET", REF), {"object": {"sha": DRAFT["target_commitish"]}})
            status, headers, _ = self.raw(server, "GET", PUBLIC)
            self.assertEqual(status, 302)
            origin = f"http://127.0.0.1:{server.port}"
            self.assertTrue(headers["Location"].startswith(origin + "/signed/"))
            signed = headers["Location"][len(origin):]
            self.assertEqual(self.raw(server, "GET", signed)[2], b"fixture")
            self.assertEqual(self.raw(server, "GET", signed)[0], 403)
            with c.open(PUBLIC) as response:
                self.assertEqual(response.read(), b"fixture")

    def test_small_pages_include_drafts_and_end_with_empty_page(self):
        with Server(self.root, page_size=2) as server:
            c = loopback.Client(server.port)
            releases = [c.json("POST", RELEASES, dict(DRAFT, tag_name=f"{TAG}-{i}")) for i in range(2, 7)]
            rid = releases[0]["id"]
            assets = [c.upload(rid, f"part-{i}", self.source) for i in range(5)]
            for path, expected in [(RELEASES, releases[::-1]), (f"{RELEASES}/{rid}/assets", assets)]:
                for n in range(4):
                    self.assertEqual(c.json("GET", f"{path}?page={n+1}&per_page=30"), expected[2*n:2*n+2])
                self.assertEqual(c.json("GET", path + "?page=2&per_page=1"), expected[1:2])
                self.status(400, c.json, "GET", path + "?page=0")

    def test_dropped_upload_and_lost_acknowledgement(self):
        data = b"x" * (CHUNK * 2 + 1)
        self.source.write_bytes(data)
        with Server(self.root) as server:
            c = loopback.Client(server.port)
            rid = c.json("POST", RELEASES, DRAFT)["id"]
            assets = f"{RELEASES}/{rid}/assets"
            server.fault("drop_upload", NAME)
            with self.assertRaises(OSError):
                c.upload(rid, NAME, self.source)
            self.assertEqual(c.json("GET", assets), [])
            server.fault("lost_reply", NAME)
            with self.assertRaises(OSError):
                c.upload(rid, NAME, self.source)
            self.assertEqual(server.events, [dict(method="POST", name=NAME, status=0, range=None)] * 2)
        with Server(self.root) as server:
            c = loopback.Client(server.port)
            asset, = c.json("GET", assets)
            self.assertEqual(asset["digest"], "sha256:" + hashlib.sha256(data).hexdigest())
            with c.open(f"{RELEASES}/assets/{asset['id']}") as response:
                self.assertEqual(response.read(), data)

    def test_range_faults_are_one_shot_and_do_not_modify_bytes(self):
        data = bytes(range(256)) * (CHUNK // 256 + 1)
        self.source.write_bytes(data)
        start, end = CHUNK - 4, CHUNK + 5
        expected = data[start:end + 1]
        size = len(data)
        with Server(self.root) as server:
            c = loopback.Client(server.port)
            rid = c.json("POST", RELEASES, DRAFT)["id"]
            c.upload(rid, NAME, self.source)
            c.json("PATCH", f"{RELEASES}/{rid}", {"draft": False})
            server.events.clear()

            def fetch():
                with c.open(PUBLIC, start, len(expected)) as response:
                    return response.status, response.getheader("Content-Range"), response.read()

            valid = (206, f"bytes {start}-{end}/{size}", expected)
            server.fault("expire", NAME)
            self.assertEqual(fetch(), valid)
            self.assertEqual(server.events, [dict(method="GET", name=NAME, status=s, range=f"bytes={start}-{end}")
                                             for s in (302, 403, 302, 206)])
            self.assertEqual(c.received, len(expected))
            for kind, result in [
                ("ignore_range", (200, None, data)),
                ("bad_offset", (206, f"bytes {start+1}-{end}/{size}", expected)),
                ("bad_total", (206, f"bytes {start}-{end}/{size+1}", expected)),
                ("corrupt", (206, valid[1], bytes([expected[0] ^ 1]) + expected[1:])),
            ]:
                with self.subTest(kind=kind):
                    server.fault(kind, NAME)
                    self.assertEqual(fetch(), result)
                    self.assertEqual(fetch(), valid)
            server.fault("truncate", NAME)
            before = c.received
            with self.assertRaises(OSError):
                fetch()
            self.assertEqual(c.received - before, len(expected) - 1)
            self.assertEqual(fetch(), valid)
            with self.assertRaises(loopback.StatusError) as error, c.open(PUBLIC, size, 1):
                self.fail("accepted unsatisfiable range")
            self.assertEqual(error.exception.status, 416)

    def test_no_auth_foreign_hosts_deletion_or_path_traversal(self):
        with Server(self.root) as server:
            self.assertEqual(server.server_address, ("127.0.0.1", server.port))
            for headers in [{"Host": "outside.invalid"}, {"Authorization": "fixture"},
                            {"Proxy-Authorization": "fixture"}, {"Cookie": "fixture"}]:
                status, _, body = self.raw(server, "POST", RELEASES, **headers)
                self.assertEqual(status, 403)
                self.assertEqual(set(json.loads(body)), {"message"})
            c = loopback.Client(server.port)
            self.assertEqual(c.json("GET", RELEASES), [])
            self.status(422, c.json, "POST", RELEASES, dict(DRAFT, tag_name="../bad"))
            rid = c.json("POST", RELEASES, DRAFT)["id"]
            for name in ("../bad", "x/y", "x\\y", "x:bad", ".."):
                self.status(422, c.upload, rid, name, self.source)
            asset = c.upload(rid, NAME, self.source)
            for path in [f"{RELEASES}/{rid}", f"{RELEASES}/assets/{asset['id']}"]:
                self.assertEqual(self.raw(server, "DELETE", path)[0], 405)
                self.assertEqual(self.raw(server, "PUT", path)[0], 405)
            self.assertEqual(c.json("GET", f"{RELEASES}/{rid}/assets"), [asset])

    def test_refuse_unrelated_files(self):
        self.root.mkdir()
        marker = self.root / "simulation.sqlite3"
        marker.write_bytes(b"unrelated")
        with self.assertRaises(ValueError):
            Server(self.root)
        self.assertEqual(marker.read_bytes(), b"unrelated")

    def test_process_exit_mid_transaction_preserves_prior_upload(self):
        with Server(self.root) as server:
            client = loopback.Client(server.port)
            rid = client.json("POST", RELEASES, DRAFT)["id"]
            original = client.upload(rid, NAME, self.source)
        # Abrupt exit of a dedicated child writing only the disposable simulator.
        db = self.root / "simulation.sqlite3"
        program = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=2")
db.execute("INSERT INTO assets(release_id,name,size) VALUES(1,'partial.tar',1)")
db.execute("INSERT INTO chunks VALUES (2,0,zeroblob(1048576))")
os._exit(0)
"""
        subprocess.run([sys.executable, "-I", "-S", "-B", "-c", program, str(db)], check=True, timeout=30)
        self.assertTrue((self.root / "simulation.sqlite3-journal").exists())
        with Server(self.root) as server:
            client = loopback.Client(server.port)
            self.assertEqual(client.json("GET", f"{RELEASES}/{rid}/assets"), [original])
            self.assertEqual(client.upload(rid, "partial.tar", self.source)["size"], 7)

    def test_refuse_linked_roots(self):
        self.root.mkdir()
        link = self.root.parent / "link"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("directory symlink creation unavailable")
            # Windows can create a directory junction without symlink privileges.
            import _winapi
            _winapi.CreateJunction(str(self.root), str(link))
            self.addCleanup(link.rmdir)
        with self.assertRaises(ValueError):
            Server(link / "new")
        self.assertFalse((self.root / "new").exists())
