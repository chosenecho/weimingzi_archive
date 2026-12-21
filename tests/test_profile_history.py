from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.archive_v2 import ArchiveStore, ArchiveV2Error
from scripts.archive_v2.profile_history import HISTORY_PATH, export_history
from scripts.archive_v2.snapshot import build_public_store, update_public_store


TARGET = "bili_23191782"
START = datetime(2026, 11, 24, 9, 48, 37, tzinfo=timezone.utc)


def stamp(index: int) -> str:
    return (START + timedelta(hours=index)).isoformat()


class ProfileHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.database = self.root / "private #1.db"
        self.source = self.root / "source"
        self.output = self.source / HISTORY_PATH
        self.store = ArchiveStore.initialize(self.root / "archive")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
                CREATE TABLE profile_snapshots(
                    id INTEGER PRIMARY KEY, target_id TEXT, fetched_at TEXT,
                    follower INTEGER, following INTEGER, archive_views INTEGER,
                    likes INTEGER, private_note TEXT DEFAULT '/opt/private'
                );
                CREATE TABLE sync_runs(cookie TEXT);
                INSERT INTO sync_runs VALUES('private cookie');
                INSERT INTO profile_snapshots(target_id,fetched_at)
                    VALUES('bili_other','not a timestamp');
            """)

    def append(self, *indices):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executemany(
                """
                INSERT INTO profile_snapshots(
                    target_id, fetched_at, follower, following, archive_views, likes
                ) VALUES(?,?,?,NULL,0,123456)
            """,
                [(TARGET, stamp(index), index) for index in indices],
            )

    def ingest(self, sequence):
        return self.store.ingest_tree(
            self.source,
            platform="bilibili",
            target_id=TARGET,
            delivery_key=f"history-{sequence}",
            sequence=sequence,
            observed_at=stamp(700 + sequence),
            source_kind="test",
        )

    def test_read_only_filtered_deterministic_export(self):
        self.append(1, 0, 1)
        before = self.database.read_bytes()
        self.assertEqual(export_history(self.database, self.source, TARGET), 2)
        first = self.output.read_bytes()
        self.assertEqual(
            json.loads(first),
            [
                dict(
                    target_id=TARGET,
                    fetched_at=stamp(i),
                    follower=i,
                    following=None,
                    archive_views=0,
                    likes=123456,
                )
                for i in range(2)
            ],
        )
        export_history(self.database, self.source, TARGET)
        self.assertEqual(first, self.output.read_bytes())
        self.assertEqual(before, self.database.read_bytes())
        missing = self.root / "absent.db"
        with self.assertRaises(sqlite3.OperationalError):
            export_history(missing, self.source, TARGET)
        self.assertFalse(missing.exists())
        with self.assertRaises(ArchiveV2Error):
            export_history(self.database, self.source, "bili_other")

    def test_invalid_rows_do_not_overwrite_or_leak(self):
        self.append(1)
        export_history(self.database, self.source, TARGET)
        original = self.output.read_bytes()
        for timestamp, follower in [
            ("2026-02-30T00:00:00+00:00", 1),
            ("/opt/private", 1),
            (stamp(2), "/opt/private"),
            (stamp(2), -1),
            (stamp(2), 2.5),
            (stamp(1), 99),
        ]:
            with self.subTest(timestamp=timestamp, follower=follower):
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute("DELETE FROM profile_snapshots WHERE id>2")
                    db.execute(
                        """
                        INSERT INTO profile_snapshots(target_id,fetched_at,follower)
                        VALUES(?,?,?)
                    """,
                        (TARGET, timestamp, follower),
                    )
                with self.assertRaises(ArchiveV2Error) as error:
                    export_history(self.database, self.source, TARGET)
                self.assertNotIn("/opt/private", str(error.exception))
                self.assertEqual(self.output.read_bytes(), original)

    def test_full_backfill_then_append_search_and_public_projection(self):
        self.append(*range(619))
        self.assertEqual(export_history(self.database, self.source, TARGET), 619)
        self.assertEqual(self.ingest(0)["new_records"], 619)
        public, _ = build_public_store(self.store, self.root / "public")
        self.append(619)
        export_history(self.database, self.source, TARGET)
        self.assertEqual(self.ingest(1)["new_records"], 1)
        self.assertEqual(self.ingest(2)["new_records"], 0)
        update_public_store(self.store, public)
        for store in (self.store, public):
            with store.connection() as db:
                records = db.execute("""
                    SELECT item_key,published_at,payload_json FROM records
                    WHERE kind='profile_snapshot' ORDER BY item_key
                """).fetchall()
                self.assertEqual(len(records), 620)
                self.assertEqual(
                    [r["item_key"] for r in records], [stamp(i) for i in range(620)]
                )
                self.assertEqual(records[-1]["published_at"], stamp(619))
                self.assertEqual(
                    json.loads(records[-1]["payload_json"])["follower"], 619
                )
                self.assertEqual(
                    db.execute("""
                    SELECT count(*) FROM search_fts
                    WHERE kind='profile_snapshot' AND search_fts MATCH '123456'
                """).fetchone()[0],
                    620,
                )

    def test_invalid_batch_cannot_partially_index(self):
        self.append(0, 1)
        export_history(self.database, self.source, TARGET)
        data = json.loads(self.output.read_bytes())
        for index, change in enumerate(
            [
                {"target_id": "bili_other"},
                {"likes": True},
                {"cookie": "private"},
                {"fetched_at": "/opt/private"},
            ]
        ):
            with self.subTest(change=change):
                self.output.write_text(
                    json.dumps([data[0], data[1] | change]), encoding="utf8"
                )
                self.assertEqual(self.ingest(index)["new_records"], 0)
        with self.store.connection() as db:
            errors = db.execute("SELECT metadata_json FROM file_versions").fetchall()
            self.assertTrue(
                all("extract_error" in r[0] and "private" not in r[0] for r in errors)
            )
