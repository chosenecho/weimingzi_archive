"""Release control metadata tests; all network activity is mocked."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import archive_common as common
import restore

BASE = 'asr-base-2017.12.14-2026.07.17'
DELTA = 'asr-delta-2018.01.01-2018.01.02'
HASH = 'a' * 64


def manifest(tag=BASE, version=1):
    value = {'schema_version': version, 'tag': tag, 'modules': ['asr'], 'release_type': 'base', 'assets': []}
    if version == 2:
        value.update(db_schema_version=1, changes={'name': 'CHANGES.jsonl', 'sha256': HASH})
    return value


def index():
    return {'schema_version': 1, 'streams': {'asr': {'base': {'tag': BASE, 'manifest_sha256': HASH}, 'deltas': [
        {'tag': DELTA, 'manifest_sha256': HASH, 'base_tag': BASE, 'parent_tag': BASE, 'sequence': 1}]}}}


class ReleaseResolutionTests(unittest.TestCase):
    def tearDown(self):
        restore.MANIFEST_PINS.clear()
        restore.RELEASE_ENTRIES.clear()

    def test_index_includes_historical_backfill_and_pins(self):
        with patch.object(restore, 'fetch_remote_index', return_value=index()):
            self.assertEqual(restore.resolve_latest_tags_by_module('owner/repo', ['asr']), [('asr', BASE), ('asr', DELTA)])
        self.assertEqual(restore.MANIFEST_PINS[DELTA], HASH)

    def test_no_deltas(self):
        with patch.object(restore, 'fetch_remote_index', return_value=index()):
            self.assertEqual(restore.resolve_latest_tags_by_module('o/r', ['asr'], False), [('asr', BASE)])

    def test_remote_default_branch_contents_endpoint(self):
        import base64
        payload = {'encoding': 'base64', 'content': base64.b64encode(json.dumps(index()).encode()).decode()}
        with patch.object(restore, 'fetch_json_with_retry', return_value=payload) as fetch:
            self.assertEqual(restore.fetch_remote_index('o/r'), index())
        self.assertEqual(fetch.call_args.args[0], 'https://api.github.com/repos/o/r/contents/catalog/releases.json')

    def test_paginated_fallback_finds_base_after_fifty_deltas(self):
        releases = [{'tag_name': f'asr-delta-2020.01.01-2020.01.{i:02d}', 'published_at': '2026'} for i in range(1, 51)]
        releases.append({'tag_name': BASE, 'published_at': '2025'})
        def fetch(url):
            return releases[:50] if 'page=1' in url else releases[50:]
        def metadata(repo, tag):
            # Only one is applicable; other historical chains belong to another base.
            return dict(manifest(tag), release_type='delta', base_tag=BASE if tag == releases[0]['tag_name'] else 'older-base')
        with patch.object(restore, 'fetch_remote_index', return_value=None), patch.object(restore, 'fetch_json_with_retry', side_effect=fetch) as fetcher, patch.object(restore, 'fetch_release_manifest', side_effect=metadata):
            result = restore.resolve_latest_tags_by_module('o/r', ['asr'])
        self.assertEqual(result, [('asr', BASE), ('asr', releases[0]['tag_name'])])
        self.assertEqual(fetcher.call_count, 2)

    def test_fallback_rejects_missing_dependency_evidence(self):
        releases = [{'tag_name': BASE}, {'tag_name': DELTA}]
        with patch.object(restore, 'fetch_remote_index', return_value=None), patch.object(restore, 'fetch_json_with_retry', return_value=releases), patch.object(restore, 'fetch_release_manifest', return_value=manifest(DELTA)):
            with self.assertRaisesRegex(RuntimeError, 'dependency evidence'):
                restore.resolve_latest_tags_by_module('o/r', ['asr'])

    def test_bad_index_chains(self):
        for key, value in [('parent_tag', 'missing'), ('sequence', 2), ('base_tag', 'other')]:
            bad = index()
            bad['streams']['asr']['deltas'][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                common.load_release_index(bad)
        bad = index()
        bad['streams']['asr']['deltas'].append(copy.deepcopy(bad['streams']['asr']['deltas'][0]))
        with self.assertRaises(ValueError):
            common.load_release_index(bad)

    def test_existing_v1_manifests(self):
        paths = list((Path(__file__).resolve().parents[1] / 'manifests').glob('*/MANIFEST.json'))
        self.assertGreaterEqual(len(paths), 4)
        for path in paths:
            common.validate_manifest(json.loads(path.read_text(encoding='utf-8')))

    def test_v2_and_future_schema_validation(self):
        common.validate_manifest(manifest(version=2))
        bad = manifest(version=2)
        bad.update(tag=DELTA, release_type='delta', base_tag=BASE, parent_tag=BASE, sequence=1)
        common.validate_manifest(bad)
        for field, value in [('schema_version', 3), ('db_schema_version', 2), ('parent_tag', None), ('sequence', 0)]:
            item = dict(bad, **{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                common.validate_manifest(item)

    def test_index_update_digest_append_and_idempotency(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'MANIFEST.json'
            base = manifest()
            common.atomic_write_json(path, base)
            common.update_release_index(root, base, path)
            delta = dict(manifest(DELTA, 2), release_type='delta', base_tag=BASE, parent_tag=BASE, sequence=1)
            common.atomic_write_json(path, delta)
            result = common.update_release_index(root, delta, path)
            self.assertEqual(result['streams']['asr']['deltas'][0]['manifest_sha256'], common.sha256_file(path))
            self.assertEqual(common.update_release_index(root, delta, path), result)
            common.atomic_write_json(path, base)
            self.assertEqual(common.update_release_index(root, base, path), result)
            delta['sequence'] = 2
            common.atomic_write_json(path, delta)
            with self.assertRaises(ValueError):
                common.update_release_index(root, delta, path)

    def test_manifest_rejects_bad_asset_contracts_and_names(self):
        value = manifest()
        asset = {'name': 'text.tar.gz', 'module': 'asr', 'group': 'bili_23191782', 'tier': 'light', 'kind': 'text+srt', 'sha256': HASH, 'files': 1, 'archive_bytes': 10, 'raw_bytes': 20}
        value['assets'] = [asset]
        for field, invalid in [('name', 'C:asset.tar.gz'), ('name', 'bad\x00.tar.gz'), ('module', 'archive'), ('tier', 'other'), ('kind', 'other'), ('archive_bytes', 2 * 1024 ** 3), ('group', 'other')]:
            bad = copy.deepcopy(value)
            bad['assets'][0][field] = invalid
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                common.validate_manifest(bad)
        value['total_archive_bytes'] = 999
        with self.assertRaises(ValueError):
            common.validate_manifest(value)
        for invalid in (None, [], ''):
            value = manifest(version=2)
            value['changes'] = invalid
            with self.assertRaises(ValueError):
                common.validate_manifest(value)

    def test_tar_metadata_determinism_and_duplicate_rejection(self):
        import os
        import tarfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'input.txt'; source.write_text('hello', encoding='utf-8')
            a = root / 'a.tar.gz'; b = root / 'b.tar.gz'
            self.assertEqual(common.build_tar_gz(a, [(source, 'data/example.txt')]), (1, 5))
            os.utime(source, (1_000_000, 1_000_000))
            common.build_tar_gz(b, [(source, 'data/example.txt')])
            self.assertEqual(a.read_bytes(), b.read_bytes())
            with tarfile.open(a, 'r:gz') as archive:
                entry = archive.getmembers()[0]
                self.assertEqual((entry.uid, entry.gid, entry.mtime, entry.uname, entry.gname, entry.mode), (0, 0, 0, '', '', 0o644))
            with self.assertRaisesRegex(ValueError, 'Duplicate'):
                common.build_tar_gz(b, [(source, 'x'), (source, 'x')])
            for name in ('../x', 'C:foo', '/absolute', 'a/../b'):
                with self.assertRaises(ValueError):
                    common.build_tar_gz(b, [(source, name)])

    def test_index_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'index.json'
            common.atomic_write_json(path, index())
            self.assertEqual(common.load_release_index(path), index())


if __name__ == '__main__':
    unittest.main()
