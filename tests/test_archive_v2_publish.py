from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
from contextlib import closing
import unittest
from unittest.mock import patch

from scripts.archive_v2 import ArchiveStore, ArchiveV2Error
from scripts.archive_v2.publish import (
    INDEX_PATH,
    append_release,
    install_release_metadata,
    new_index,
    publish_package,
    release_files,
    release_record,
)
from scripts.archive_v2.release import (
    pack_base_release,
    record_base_release,
)
from scripts.archive_v2.snapshot import build_public_store
from scripts.publish_archive_v2 import run_incremental
from scripts.restore_archive_v2 import main as restore_main


def digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


class FakeBackend:
    def __init__(self) -> None:
        self.releases: dict[str, dict] = {}
        self.uploaded: list[str] = []

    def get_release(self, tag: str):
        return self.releases.get(tag)

    def create_draft(self, tag: str, manifest_sha256: str, files: list[Path]) -> None:
        self.releases[tag] = {
            "isDraft": True,
            "assets": [
                {
                    "name": path.name,
                    "state": "uploaded",
                    "size": path.stat().st_size,
                    "digest": "sha256:" + digest(path),
                }
                for path in files
            ],
        }

    def upload_missing(self, tag: str, files: list[Path]) -> None:
        release = self.releases[tag]
        release["assets"].extend(
            {
                "name": path.name,
                "state": "uploaded",
                "size": path.stat().st_size,
                "digest": "sha256:" + digest(path),
            }
            for path in files
        )
        self.uploaded.extend(path.name for path in files)

    def publish_draft(self, tag: str) -> None:
        self.releases[tag]["isDraft"] = False


class ArchiveV2PublishTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "note.txt").write_text("first", encoding="utf-8")
        self.private = ArchiveStore.initialize(self.root / "private")
        self.private.ingest_tree(
            self.source,
            platform="bilibili",
            target_id="bili_test",
            delivery_key="base",
            sequence=0,
            observed_at="2026-01-01T00:00:00+00:00",
        )
        self.public, _ = build_public_store(
            self.private,
            self.root / "public",
            observed_at="2026-01-01T00:00:00+00:00",
        )
        self.base_tag = "archive-v2-base-2017.01.01-2026.01.01"
        self.base = self.root / "base"
        pack_base_release(
            self.public,
            self.base,
            tag=self.base_tag,
            created_at="2026-01-01T00:00:00+00:00",
        )
        record_base_release(self.public, self.base)
        self.repository = "chosenecho/weimingzi_archive"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_idempotent_source_prefix_reuses_the_complete_delivery(self) -> None:
        store = ArchiveStore.initialize(self.root / "idempotent")
        first = store.ingest_tree(
            self.source,
            platform="bilibili",
            target_id="bili_test",
            idempotent_key_prefix="upstream:bilibili:",
            sequence=0,
            observed_at="2026-01-01T00:00:00+00:00",
        )
        second = store.ingest_tree(
            self.source,
            platform="bilibili",
            target_id="bili_test",
            idempotent_key_prefix="upstream:bilibili:",
            sequence=1,
            observed_at="2026-01-02T00:00:00+00:00",
        )
        self.assertFalse(first["unchanged_delivery"])
        self.assertTrue(second["unchanged_delivery"])
        with store.connection(read_only=True) as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM deliveries").fetchone()[0],
                1,
            )

    def test_index_and_metadata_are_idempotent_and_keep_ancestry(self) -> None:
        index = new_index(self.repository)
        base = release_record(self.base)
        indexed = append_release(index, base)
        self.assertEqual(indexed["base_tag"], self.base_tag)
        self.assertEqual(append_release(indexed, base), indexed)
        with self.assertRaisesRegex(ArchiveV2Error, "base tag is inconsistent"):
            append_release(index, dict(base, tag="archive-v2-delta-2026.01.02-2026.01.02"))

        metadata_repo = self.root / "metadata"
        install_release_metadata(metadata_repo, self.base, repository=self.repository)
        install_release_metadata(metadata_repo, self.base, repository=self.repository)
        manifest = metadata_repo / "manifests" / self.base_tag / "ARCHIVE-V2-RELEASE.json"
        self.assertEqual(digest(manifest), digest(self.base / "ARCHIVE-V2-RELEASE.json"))
        saved = json.loads((metadata_repo / INDEX_PATH).read_text(encoding="utf-8"))
        self.assertEqual(saved["releases"], [base])

    def test_publish_resumes_partial_draft_and_requires_remote_digests(self) -> None:
        _, files, expected = release_files(self.base)
        record = release_record(self.base)
        backend = FakeBackend()
        backend.releases[record["tag"]] = {
            "isDraft": True,
            "assets": [
                {
                    "name": files[0].name,
                    "state": "uploaded",
                    "digest": "sha256:" + expected[files[0].name],
                }
            ],
        }
        published = publish_package(self.base, backend)
        self.assertEqual(published, record)
        self.assertEqual(len(backend.uploaded), len(files) - 1)
        self.assertFalse(backend.releases[record["tag"]]["isDraft"])
        backend.releases[record["tag"]]["assets"][0]["digest"] = "sha256:" + "0" * 64
        with self.assertRaisesRegex(ArchiveV2Error, "digest mismatch"):
            publish_package(self.base, backend)

    def test_worker_publishes_one_local_delta_then_reports_no_change(self) -> None:
        metadata_repo = self.root / "repo"
        install_release_metadata(metadata_repo, self.base, repository=self.repository)
        (self.source / "note.txt").write_text("second", encoding="utf-8")
        arguments = dict(
            private_store=self.private.root,
            public_store=self.public.root,
            work_root=self.root / "work",
            repo_root=metadata_repo,
            repository=self.repository,
            sources=[("bilibili", "bili_test", self.source)],
            publish=False,
        )
        with patch("scripts.publish_archive_v2._prepare_checkout"):
            first = run_incremental(**arguments)
            second = run_incremental(**arguments)
        self.assertTrue(first["packaged"])
        self.assertEqual(first["changed_count"], 1)
        self.assertFalse(second["published"])
        self.assertEqual(second["changed_count"], 0)
        self.assertFalse((self.root / "work" / "pending.json").exists())

    def test_profile_history_is_published_and_restored_with_regular_changes(self) -> None:
        repo = self.root / "repo"
        install_release_metadata(repo, self.base, repository=self.repository)
        db = self.root / "upstream.db"
        with closing(sqlite3.connect(db)) as upstream:
            upstream.execute(
                "CREATE TABLE profile_snapshots(target_id, fetched_at, follower, "
                "following, archive_views, likes, private_note)"
            )
            upstream.execute(
                "INSERT INTO profile_snapshots VALUES "
                "('bili_23191782','2026-01-01T02:00:00+00:00',10,2,30,5,'private-note')"
            )
            upstream.commit()
        args = dict(
            private_store=self.private.root, public_store=self.public.root,
            work_root=self.root / "work", repo_root=repo, repository=self.repository,
            sources=[("bilibili", "bili_23191782", self.source)],
            profile_db=db, publish=False,
        )
        with patch("scripts.publish_archive_v2._prepare_checkout"):
            batch = run_incremental(**args)
            self.assertEqual(batch["changed_count"], 2)
            self.assertEqual(batch["ingested"][-1]["observations"], 1)
            self.assertEqual(run_incremental(**args)["changed_count"], 0)
        delta, = (self.root / "work" / "releases").iterdir()
        dest = self.root / "fresh"
        with patch("sys.stdout"):
            self.assertEqual(restore_main([
                "--release-dir", str(self.base), "--release-dir", str(delta),
                "--dest", str(dest),
            ]), 0)
        with ArchiveStore(dest).connection(read_only=True) as conn:
            rows = conn.execute(
                "SELECT payload_json FROM records WHERE kind='profile_snapshot'"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0][0])["follower"], 10)
            self.assertNotIn("private-note", rows[0][0])
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM search_fts WHERE kind='profile_snapshot'"
            ).fetchone()[0], 1)

    def test_offline_restore_entry_accepts_only_the_new_chain(self) -> None:
        destination = self.root / "restored"
        with patch("sys.stdout"):
            code = restore_main(
                [
                    "--release-dir",
                    str(self.base),
                    "--dest",
                    str(destination),
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue((destination / "catalog.sqlite").is_file())


if __name__ == "__main__":
    unittest.main()
