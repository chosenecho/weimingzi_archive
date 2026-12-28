"""Real loopback HTTP, synthetic M1 stores and isolated recommendation catalogs."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import loopback
import manifest
import mock_releases
import publish
import restore

BASE = "archive-base-2026.12.28"
DELTA = "archive-delta-2026.12.29"
REV = "a" * 40
API = "/repos/chosenecho/weimingzi_archive"
RELEASES = API + "/releases"


class PublishTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = root / "store"
        self.state = root / "state"
        service = mock_releases.Server(root / "simulator", page_size=3)
        self.server = service.__enter__()
        self.addCleanup(service.__exit__, None, None, None)
        self.client = loopback.Client(self.server.port)
        self.source = root / "sample"
        self.source.write_bytes(b"synthetic data")
        self.key = "bilibili/bili_23191782/example.txt"
        row = dict(platform="bilibili", target_id="bili_23191782", path="example.txt",
                   role="other", language="", size=self.source.stat().st_size,
                   sha256=manifest.sha(self.source), redacted=False, parts=[])
        self.base = manifest.create(self.store, BASE, {self.key: row}, [], {self.key: self.source},
                                    revision=REV)
        self.volume = self.base.volumes[0]["name"]
        self.count = len(list((self.store / BASE).iterdir()))

    def delta(self):
        # Only the relation table changes. Every referenced volume belongs to BASE.
        item = dict(platform="bilibili", target_id="bili_23191782", id="BVdemo",
                    kind="video", title="样本", files=[self.key], links=[])
        return manifest.create(self.store, DELTA, self.base.files, [item], {}, parent=self.base)

    def publish(self, tag=BASE, *, promote=False):
        return publish.rehearse(self.client, self.store, tag, self.state, REV, promote=promote)

    def progress(self, tag=BASE):
        return self.state / "progress" / f"{tag}.json"

    def test_paged_draft_rebuild_progress_and_idempotent_promotion(self):
        draft = self.publish()
        # Releases are newest first, so the target is now beyond the first page.
        for n in range(4):
            self.client.json("POST", RELEASES, dict(tag_name=f"archive-base-2026.12.0{n+1}",
                                                    target_commitish=REV, body="other", draft=True))
        self.assertEqual((draft["phase"], draft["uploaded"]), ("draft", self.count))
        self.assertEqual(draft["sent"], sum(p.stat().st_size for p in (self.store / BASE).iterdir()))
        self.assertIsNone(manifest.registry(self.state)["latest"])
        progress = manifest.decode(self.progress().read_bytes())
        self.assertEqual(progress["assets"][self.volume]["sha256"], self.base.volumes[0]["sha256"])
        self.progress().unlink()
        recovered = self.publish()
        self.assertEqual(recovered["release_id"], draft["release_id"])
        self.assertEqual((recovered["reused"], recovered["sent"]), (self.count, 0))
        self.assertEqual(self.publish(promote=True)["phase"], "registered")
        self.assertEqual(self.publish(promote=True)["sent"], 0)
        self.assertEqual(manifest.registry(self.state), manifest.registry(self.store))

    def test_dropped_upload_retries_whole_asset(self):
        self.server.fault("drop_upload", self.volume)
        with self.assertRaises(OSError):
            self.publish()
        self.assertEqual(self.publish()["uploaded"], self.count)

    def test_lost_reply_recovers_by_paginated_listing_and_reads_missing_digest(self):
        self.server.no_digest = True
        self.server.fault("lost_reply", self.volume)
        with self.assertRaises(OSError):
            self.publish()
        result = self.publish()
        self.assertEqual((result["reused"], result["uploaded"]), (1, self.count - 1))
        self.assertEqual(result["received"], sum(p.stat().st_size for p in (self.store / BASE).iterdir()))

    def test_forged_draft_never_used(self):
        self.client.json("POST", RELEASES, dict(tag_name=BASE, target_commitish=REV,
                                                draft=True, body="forged"))
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.publish(promote=True)
        self.assertEqual(self.client.sent, 0)
        self.assertIsNone(manifest.registry(self.state)["latest"])

    def test_only_missing_tag_allows_creation(self):
        get = self.client.json

        def intercepted(method, path, body=None):
            if path == f"{API}/git/ref/tags/{BASE}":
                if denied:
                    raise loopback.StatusError(403)
                return {"object": {"sha": REV}}
            return get(method, path, body)

        for denied, error in [(False, ValueError), (True, loopback.StatusError)]:
            with patch.object(self.client, "json", side_effect=intercepted) as calls:
                with self.assertRaises(error):
                    self.publish()
            self.assertTrue(all(c.args[0] == "GET" for c in calls.call_args_list))

    def test_changed_commit_or_extra_local_file_rejected_before_upload(self):
        with self.assertRaises(ValueError):
            publish.rehearse(self.client, self.store, BASE, self.state, "b" * 40)
        (self.store / BASE / "extra").write_bytes(b"not listed")
        with self.assertRaises(ValueError):
            self.publish()
        self.assertFalse(self.server.events)

    def test_wrong_bytes_even_when_remote_digest_missing(self):
        bad = self.source.with_name("bad")
        bad.write_bytes(b"x" * self.base.volumes[0]["size"])
        upload = self.client.upload
        with patch.object(self.client, "upload", side_effect=lambda rid, name, path: upload(rid, name, bad)):
            with self.assertRaisesRegex(ValueError, "摘要"):
                self.publish()
        self.server.no_digest = True
        sent = self.client.sent
        with self.assertRaisesRegex(ValueError, "摘要"):
            self.publish(promote=True)
        self.assertEqual(sent, self.client.sent)
        self.assertIsNone(manifest.registry(self.state)["latest"])

    def test_unfinished_or_extra_asset_blocks_promotion(self):
        draft = self.publish()
        get = self.client.json

        def unfinished(method, path, body=None):
            rows = get(method, path, body)
            if "/assets?page=2&" in path and rows:
                rows[-1]["state"] = "starter"
            return rows

        with patch.object(self.client, "json", side_effect=unfinished):
            with self.assertRaisesRegex(ValueError, "状态"):
                self.publish(promote=True)
        self.client.upload(draft["release_id"], "extra.txt", self.source)
        with self.assertRaisesRegex(ValueError, "计划外"):
            self.publish(promote=True)
        self.assertIsNone(manifest.registry(self.state)["latest"])

    def test_missing_parent_volume_blocks_publish_even_after_staging(self):
        self.delta()
        with self.assertRaisesRegex(ValueError, "父版本"):
            self.publish(DELTA)
        base = self.publish(promote=True)
        self.publish(DELTA)
        get = self.client.json

        def missing(method, path, body=None):
            rows = get(method, path, body)
            if path.startswith(f"{RELEASES}/{base['release_id']}/assets?"):
                return [row for row in rows if row["name"] != self.volume]
            return rows

        with patch.object(self.client, "json", side_effect=missing) as calls:
            with self.assertRaisesRegex(ValueError, "缺少引用卷"):
                self.publish(DELTA, promote=True)
        self.assertFalse(any(c.args[0] == "PATCH" for c in calls.call_args_list))
        self.assertEqual(manifest.registry(self.state)["latest"], BASE)

    def test_changed_recommendation_invalidates_staged_delta(self):
        self.publish(promote=True)
        self.delta()
        self.publish(DELTA)
        later = "archive-base-2026.12.30"
        manifest.create(self.store, later, self.base.files, [], {self.key: self.source})
        self.publish(later, promote=True)
        with self.assertRaisesRegex(ValueError, "推荐版本"):
            self.publish(DELTA, promote=True)
        self.assertEqual(manifest.registry(self.state)["latest"], later)

    def test_promote_downloads_each_dependency_volume_once(self):
        self.publish(promote=True)
        self.delta()
        self.server.events.clear()
        self.publish(DELTA, promote=True)
        reads = [e for e in self.server.events if e["name"] == self.volume and e["status"] == 200]
        self.assertEqual(len(reads), 1)

    def test_lost_patch_reply_resumes_without_repeating_patch(self):
        request = self.client.json

        def lose_reply(method, path, body=None):
            response = request(method, path, body)
            if method == "PATCH":
                raise OSError("丢失公开应答")
            return response

        with patch.object(self.client, "json", side_effect=lose_reply):
            with self.assertRaisesRegex(OSError, "丢失公开应答"):
                self.publish(promote=True)
            self.assertIsNone(manifest.registry(self.state)["latest"])
            result = self.publish(promote=True)
        self.assertEqual((result["phase"], result["sent"]), ("registered", 0))

    def test_anonymous_failure_preserves_previous_recommendation_until_recovery(self):
        self.publish(promote=True)
        self.delta()
        self.server.fault("corrupt", self.volume)
        with self.assertRaisesRegex(OSError, "已公开、未登记"):
            self.publish(DELTA, promote=True)
        self.assertEqual(manifest.registry(self.state)["latest"], BASE)
        self.assertEqual(manifest.decode(self.progress(DELTA).read_bytes())["phase"], "published_unregistered")
        result = self.publish(DELTA, promote=True)
        self.assertEqual((result["sent"], result["phase"]), (0, "registered"))

    def test_real_temporary_restore_is_required_before_registration(self):
        verify = restore.verify

        def damage(files, keys, output):
            self.assertEqual(keys, [self.key])
            sample = output / "downloads" / self.key
            self.assertEqual(sample.read_bytes(), self.source.read_bytes())
            sample.write_bytes(b"corrupted")
            return verify(files, keys, output)

        with patch.object(restore, "verify", side_effect=damage) as checked:
            with self.assertRaisesRegex(OSError, "已公开、未登记"):
                self.publish(promote=True)
        checked.assert_called_once()
        self.assertIsNone(manifest.registry(self.state)["latest"])

    def test_catalog_write_failure_retry_never_republishes(self):
        with patch.object(publish, "_register", side_effect=OSError("模拟登记失败")):
            with self.assertRaisesRegex(OSError, "已公开、未登记"):
                self.publish(promote=True)
        self.progress().unlink()
        with patch.object(self.client, "json", wraps=self.client.json) as calls:
            self.assertEqual(self.publish()["phase"], "published_unregistered")
            self.assertIsNone(manifest.registry(self.state)["latest"])
            result = self.publish(promote=True)
        self.assertTrue(all(c.args[0] == "GET" for c in calls.call_args_list))
        self.assertEqual((result["sent"], result["phase"]), (0, "registered"))
        self.assertEqual(manifest.registry(self.state)["latest"], BASE)
