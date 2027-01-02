import gzip
import json
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location(
    "asr_worker", Path(__file__).resolve().parents[2] / "deploy/asr/worker.py"
)
w = importlib.util.module_from_spec(spec)
if os.name == "nt":
    # Only main() and new packet creation use these Linux modules.
    with patch.dict(sys.modules, fcntl=object(), grp=object()):
        spec.loader.exec_module(w)
else:
    spec.loader.exec_module(w)


class Receipt(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "home"
        feed = Path(tmp.name) / "feed"
        (home / "sealed").mkdir(parents=True)
        (feed / "receipts").mkdir(parents=True)
        packet = feed / "packet.gz"
        paths = patch.multiple(w, home=home, feed=feed, packet=packet)
        paths.start()
        self.addCleanup(paths.stop)
        if os.name == "nt":
            sync = patch.object(w, "sync_directory")
            sync.start()
            self.addCleanup(sync.stop)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            create table releases(seq integer primary key,tag text unique,digest text unique);
            create table queue(item,phase,pub);
            insert into queue values('sample','ready','2026-12-31');
        """)
        batch = dict(sequence=1, tag="test", rows=[dict(item="sample")])
        self.raw = gzip.compress(w.encode(batch))
        packet.write_bytes(self.raw)
        self.digest = w.sha(self.raw)
        self.receipt = feed / "receipts" / self.digest
        self.receipt.touch()
        self.sealed = home / "sealed" / (self.digest + ".gz")

    def check_state(self, committed):
        rows = self.db.execute("select * from releases").fetchall()
        self.assertEqual(rows, [(1, "test", self.digest)] if committed else [])
        phase = self.db.execute("select phase from queue").fetchone()[0]
        self.assertEqual(phase, "published" if committed else "ready")
        if committed:
            self.assertEqual(self.sealed.read_bytes(), self.raw)
        else:
            self.assertEqual(w.packet.read_bytes(), self.raw)

    def test_requires_matching_receipt(self):
        self.receipt.rename(self.receipt.with_name("other"))
        w.seal(self.db)
        self.check_state(False)
        self.assertFalse(self.sealed.exists())

    def test_weekly_seal_and_late_arrival(self):
        w.packet.unlink()
        (w.home/'tmp').mkdir()
        self.db.executescript("""
            delete from queue;
            create table meta(k,v);
            insert into meta values('since','0');
        """)
        rows = {}
        for n in range(1, 9):
            item = f'BV{n:010}'
            files = {'media.txt': 'weekly sample'}
            rows[item] = dict(item=item, pub=f'2027-01-{n:02}', title='sample',
                              duration_sec=1, files=files,
                              sha256={k:w.sha(v.encode()) for k,v in files.items()})
            if n < 8:
                self.db.execute("insert into queue values(?, 'ready', ?)", (item, rows[item]['pub']))
        with patch.object(w, 'read_row', side_effect=rows.__getitem__), \
                patch.object(w, 'grp', Mock()), patch.object(w.os, 'chown', create=True):
            w.seal(self.db)
            self.assertFalse(w.packet.exists())
            w.seal(self.db, weekly=True)
            raw = w.packet.read_bytes()
            batch = json.loads(gzip.decompress(raw))
            self.assertEqual(len(batch['rows']), 7)
            self.assertEqual(batch['tag'], 'asr-delta-2027.01.01-2027.01.07')
            self.db.execute("insert into queue values(?, 'ready', ?)", (item, rows[item]['pub']))
            w.seal(self.db, weekly=True)
            self.assertEqual(raw, w.packet.read_bytes())
            (w.feed/'receipts'/w.sha(raw)).touch()
            w.seal(self.db)
            self.assertFalse(w.packet.exists())
            w.seal(self.db, weekly=True)
            nxt = json.loads(gzip.decompress(w.packet.read_bytes()))
            self.assertEqual(nxt['parent'], batch['tag'])
            self.assertEqual(nxt['rows'], [rows[item]])

    def test_conflicting_archive_is_preserved(self):
        self.sealed.write_bytes(b"unexpected")
        with self.assertRaisesRegex(ValueError, "sealed packet mismatch"):
            w.seal(self.db)
        self.check_state(False)
        self.assertEqual(self.sealed.read_bytes(), b"unexpected")

    def test_retry_before_commit(self):
        with patch.object(w, "sync_directory", side_effect=OSError), self.assertRaises(OSError):
            w.seal(self.db)
        self.check_state(False)
        self.assertEqual(self.sealed.read_bytes(), self.raw)
        with patch.object(w, "materialize", side_effect=AssertionError):
            w.seal(self.db)
        self.check_state(True)
        self.assertFalse(w.packet.exists())

    def test_retry_after_commit(self):
        with patch.object(Path, "unlink", side_effect=OSError), self.assertRaises(OSError):
            # The staging file cleanup also uses unlink. Start with a verified copy.
            self.sealed.write_bytes(self.raw)
            w.seal(self.db)
        self.check_state(True)
        self.assertEqual(w.packet.read_bytes(), self.raw)
        w.seal(self.db)
        w.seal(self.db)
        self.check_state(True)
        self.assertFalse(w.packet.exists())
