import json
import tarfile
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import asr_delta as delta


class AsrDelivery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dest = Path(self.temp.name) / "batch"
        files = {
            "media.txt": "测试\r\n",
            "media.srt": "",
            "media.json": ' { "future": 42 }\r\n',
        }
        self.row = dict(
            item="BV1234567890_p2",
            pub="2026-12-25",
            title="示例",
            duration_sec=1,
            files=files,
            sha256={k: delta.sha(v.encode()) for k, v in files.items()},
        )
        self.batch = dict(
            rows=[self.row],
            tag="asr-delta-2026.12.25-2026.12.25",
            created="2026-12-31T12:00:00Z",
            parent=delta.BASE,
            sequence=1,
        )

    def test_idempotent_recovery(self):
        manifest = delta.build(self.batch, self.dest)
        other = self.dest.parent / "repeat"
        delta.build(self.batch, other)
        self.assertEqual(
            {x.name: x.read_bytes() for x in other.iterdir()},
            {x.name: x.read_bytes() for x in self.dest.iterdir()},
        )
        hub = Mock()
        releases = {delta.BASE: dict(draft=False, prerelease=False)}
        assets = {}

        def create(tag, rev, name, body):
            releases[tag] = dict(
                name=name, body=body, id=1, draft=True, prerelease=False, tag_name=tag
            )
            return releases[tag]

        def upload(rid, path):
            assets[path.name] = dict(
                name=path.name, id=path.name, size=path.stat().st_size
            )
            return assets[path.name]

        hub.create.side_effect = create
        hub.assets.side_effect = lambda _: list(assets.values())
        hub.upload.side_effect = upload
        hub.get.side_effect = lambda _: releases[manifest["tag"]]
        hub.find.side_effect = releases.get
        hub._readback.side_effect = lambda name, size: delta.sha(
            (self.dest / name).read_bytes()
        )
        with patch("asr_delta.subprocess.check_output", return_value=b""):
            hub.publish.side_effect = OSError("interrupted")
            with self.assertRaises(OSError):
                delta.publish(hub, self.dest, manifest, 1, "abc")
            hub.publish.side_effect = lambda *args, **kw: releases[
                manifest["tag"]
            ].update(draft=False)
            delta.publish(hub, self.dest, manifest, 1, "abc")
            delta.publish(hub, self.dest, manifest, 1, "abc")
        self.assertEqual(hub.create.call_count, 1)
        body = hub.create.call_args.args[3]
        self.assertIn("## 变更记录", body)
        self.assertIn("| 2026-12-25 | 示例 | `BV1234567890_p2` | 00:00:01 |", body)
        self.assertEqual(body.count(delta.BASE), 1)
        self.assertEqual(hub.upload.call_count, 6)
        hub.publish.assert_called_with(1, manifest["tag"], latest=False)
        rec = json.loads((self.dest / "CHANGES.jsonl").read_bytes())
        self.assertEqual(rec["item_id"], self.row["item"])

    def test_opaque_roundtrip(self):
        second = dict(self.row, item="BV1234567890_p3")
        delta.build(dict(self.batch, rows=[self.row, second]), self.dest)
        recovered = {}
        for archive in self.dest.glob("*.tar.gz"):
            with tarfile.open(archive) as tar:
                for member in tar:
                    data = tar.extractfile(member).read()
                    if member.name.endswith(".db"):
                        db = self.dest / "check.sqlite"
                        db.write_bytes(data)
                        conn = sqlite3.connect(db)
                        self.addCleanup(conn.close)
                        self.assertEqual(
                            conn.execute(
                                "select count(distinct json_path) from media_items"
                            ).fetchone(),
                            (2,),
                        )
                    else:
                        recovered[member.name] = data
        self.assertEqual(
            recovered,
            {
                f"data/transcripts/{delta.GROUP}/{row['item']}/{name}": value.encode()
                for row in (self.row, second)
                for name, value in row["files"].items()
            },
        )

    def test_reject(self):
        for name, value in [
            ("../file.txt", "x"),
            ("a.mp3", "x"),
            ("x.json", '{"token":"private"}'),
        ]:
            with self.assertRaises(ValueError):
                delta.validate(
                    dict(
                        self.row,
                        files={name: value},
                        sha256={name: delta.sha(value.encode())},
                    )
                )

        for values in [
            dict(title="/opt/private/data"),
            dict(item="../other"),
            dict(files={**self.row["files"], "media.txt": "篡改"}),
            dict(extra="unknown"),
        ]:
            with self.assertRaises(ValueError):
                delta.validate({**self.row, **values})
        for batch in [
            dict(rows=[]),
            dict(rows=[self.row] * 2),
            dict(parent="foreign"),
            dict(tag="asr-delta-2026.12.24-2026.12.25"),
        ]:
            with self.assertRaises(ValueError):
                delta.build({**self.batch, **batch}, self.dest)

    def test_scope(self):
        with self.assertRaisesRegex(ValueError, "out of scope"):
            delta.check_scope([self.row], set())
        with patch.object(delta, "FIRST_DAY", "2000-01-01"):
            row = dict(self.row, pub="2001-01-01")
            delta.check_scope([row], set())
            with self.assertRaisesRegex(ValueError, "already in"):
                delta.check_scope([row], {(delta.GROUP, row["item"])})

    def test_empty(self):
        with (
            patch.object(delta, "public_keys", return_value=set()),
            patch.dict(
                "os.environ", GITHUB_REPOSITORY=delta.REPO, GITHUB_REF="refs/heads/main"
            ),
            patch.object(delta, "transfer", return_value=b"NO_BATCH\n"),
            patch.object(delta, "publish") as pub,
        ):
            delta.main()
            pub.assert_not_called()
