"""Ownership regressions use real packagers and process/event handshakes."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import package_staging as staging
import publish_state as ps


WORKER = r'''
import json, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
from test_change_detection import ChangeDetectionTests, GROUP
from test_publish_recovery import FakeBackend
import package_asr
import package_delta
import package_staging as staging
import publish_state as ps
root, mode, role = Path(sys.argv[3]), sys.argv[4], sys.argv[5]
fixture = ChangeDetectionTests()
fixture.setUp()
try:
    tag = 'asr-' + ('base' if mode == 'baseline' else 'delta') + '-2020.01.01-2020.01.01'
    out = staging.allocate(root / 'release_dist', 'same-label')
    if mode == 'baseline':
        with patch.object(package_asr, 'REPO_ROOT', fixture.repo):
            manifest, _ = package_asr.package_asr(tag, fixture.asr, out, [GROUP], compresslevel=1)
        pkg = {'tag': tag, 'out_dir': out, 'manifest': manifest}
    else:
        delta = fixture.detect('asr')
        pkg = package_delta.package_asr_delta(delta, tag=tag, base_tag=delta['dependency']['base_tag'], repo='fixture/archive', out_dir=out, max_part_raw_mb=1, compresslevel=1)
    result = {'out_dir': str(out), 'owner': staging.ownership(out), 'hashes': {p.name: ps.sha256_file(p) for p in out.iterdir() if p.is_file()}}
    if role == 'upload':
        class PausedBackend(FakeBackend):
            paused = False
            def upload(self, package, asset, replace):
                if not self.paused:
                    self.paused = True
                    (root / 'upload-ready.json').write_text(json.dumps(result), encoding='utf-8')
                    assert sys.stdin.readline().strip() == 'continue'
                    raise RuntimeError('injected upload interruption')
                super().upload(package, asset, replace)
        backend = PausedBackend(root)
        def promote(shadow):
            (shadow / 'catalog/value.json').write_text('new')
        try:
            ps.publish_packages([pkg], root, 'fixture/archive', promote, backend=backend, keep_dist=True)
        except RuntimeError as exc:
            assert 'injected upload' in str(exc)
        assert ps.recover_pending(root, 'fixture/archive', tag=tag, backend=backend)
        result['commits'] = backend.created_commits
        result['phase'] = json.loads(next((root / '.state/publish').glob('*.json')).read_text())['phase']
    (root / (role + '-done.json')).write_text(json.dumps(result), encoding='utf-8')
finally:
    fixture.doCleanups()
'''


class PackageStagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_explicit_output_is_empty_locked_and_preserved_on_error(self):
        empty = self.root / 'locked-empty'
        empty.mkdir()
        with staging._directory_lock(empty):
            with self.assertRaisesRegex(RuntimeError, 'Another packaging'):
                with staging.owned_output(empty):
                    pass
        out = self.root / 'custom'
        with self.assertRaisesRegex(ValueError, 'interruption'):
            with staging.owned_output(out):
                (out / 'asset').write_bytes(b'original')
                with self.assertRaisesRegex(RuntimeError, 'Another packaging|new or empty'):
                    with staging.owned_output(out):
                        pass
                raise ValueError('interruption')
        with self.assertRaisesRegex(RuntimeError, 'new or empty'):
            with staging.owned_output(out):
                pass
        self.assertEqual((out / 'asset').read_bytes(), b'original')
        self.assertFalse(staging.cleanup(out, staging.ownership(out)))
        self.assertTrue(out.is_dir())

    def test_cleanup_needs_matching_managed_ownership(self):
        out = staging.allocate(self.root / 'release_dist', 'tag')
        with staging.owned_output(out):
            (out / 'asset').write_text('original')
        receipt = staging.ownership(out)
        with self.assertRaisesRegex(ValueError, 'ownership'):
            staging.cleanup(out, dict(receipt, run_id='wrong'))
        self.assertTrue(out.is_dir())
        self.assertTrue(staging.cleanup(out, receipt))
        self.assertFalse(out.exists())

    def test_all_packagers_reject_existing_products_before_reading_sources(self):
        import package_asr, package_archive, package_polished, package_delta, polished_delta
        out = self.root / 'existing'
        out.mkdir()
        (out / 'asset').write_bytes(b'preserve')
        calls = [
            lambda: package_asr.package_asr('tag', self.root, out, []),
            lambda: package_archive.package_archive('tag', self.root, self.root, out, []),
            lambda: package_polished.package_polished('tag', self.root, out, []),
            lambda: package_delta.package_asr_delta({}, tag='tag', base_tag='base', repo='fixture/archive', out_dir=out, max_part_raw_mb=1, compresslevel=1),
            lambda: package_delta.package_archive_delta({}, tag='tag', base_tag='base', repo='fixture/archive', out_dir=out, max_part_raw_mb=1, compresslevel=1),
            lambda: polished_delta.package_polished_delta({}, tag='tag', base_tag='base', repo='fixture/archive', out_dir=out),
        ]
        for call in calls:
            with self.subTest(call=call), self.assertRaisesRegex(RuntimeError, 'new or empty'):
                call()
        self.assertEqual((out / 'asset').read_bytes(), b'preserve')

    def test_legacy_journal_resumes_original_flat_directory_and_retains_it(self):
        from test_publish_recovery import PublishRecoveryTests
        case = PublishRecoveryTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.backend.fault = 'upload'
        with self.assertRaisesRegex(RuntimeError, 'interruption'):
            ps.publish_packages([case.pkg], case.root, 'fixture/archive', case.callback,
                                keep_dist=False, backend=case.backend)
        journal = next((case.root / '.state/publish').glob('*.json'))
        state = json.loads(journal.read_text(encoding='utf-8'))
        state['packages'][0].pop('staging_owner', None)
        journal.write_text(json.dumps(state), encoding='utf-8')
        before = ps.sha256_file(case.out / 'asr-text.tar.gz')
        self.assertTrue(case.resume(tag=case.pkg['tag']))
        self.assertEqual(case.state()['phase'], 'complete')
        self.assertEqual(case.state()['packages'][0]['out_dir'], str(case.out.resolve()))
        self.assertEqual(ps.sha256_file(case.out / 'asr-text.tar.gz'), before)
        self.assertEqual(case.backend.created_commits, 1)

    def test_publication_records_and_cleans_only_managed_task_outputs(self):
        import shutil
        from test_publish_recovery import PublishRecoveryTests
        case = PublishRecoveryTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        out = staging.allocate(case.root / 'release_dist', case.pkg['tag'])
        with staging.owned_output(out):
            for source in case.out.iterdir():
                shutil.copy2(source, out / source.name)
        receipt = staging.ownership(out)
        package = dict(case.pkg, out_dir=out)
        ps.publish_packages([package], case.root, 'fixture/archive', case.callback,
                            keep_dist=False, backend=case.backend)
        self.assertEqual(case.state()['packages'][0]['staging_owner'], receipt)
        self.assertFalse(out.exists())
        self.assertTrue(case.out.is_dir())

    def test_duplicate_pending_tag_lists_conflicts_without_effects(self):
        folder = self.root / '.state/publish'
        folder.mkdir(parents=True)
        for txid in ('one', 'two'):
            state = {'schema_version': ps.STATE_VERSION, 'id': txid, 'repo': 'fixture/archive', 'phase': 'prepared', 'metadata': [], 'packages': [{'tag': 'same', 'out_dir': str(self.root / txid)}]}
            (folder / (txid + '.json')).write_text(json.dumps(state))
        with self.assertRaisesRegex(RuntimeError, 'Multiple unfinished.*one.*two'):
            ps.recover_pending(self.root, 'fixture/archive', tag='same')

    def test_multistream_resume_checks_every_selected_transaction_tag(self):
        from unittest.mock import patch
        folder = self.root / '.state/publish'
        folder.mkdir(parents=True)
        definitions = {'one': ['asr-unique', 'archive-shared'],
                       'two': ['archive-shared'],
                       'three': ['polished-unrelated']}
        original = {}
        for txid, tags in definitions.items():
            state = {'schema_version': ps.STATE_VERSION, 'id': txid,
                     'repo': 'fixture/archive', 'phase': 'prepared', 'metadata': [],
                     'packages': [{'tag': tag, 'out_dir': str(self.root / txid / tag)} for tag in tags]}
            path = folder / (txid + '.json')
            path.write_text(json.dumps(state), encoding='utf-8')
            original[path] = path.read_bytes()
        with patch.object(ps, '_run_transaction') as run:
            with self.assertRaisesRegex(RuntimeError, 'archive-shared.*one.*two'):
                ps.recover_pending(self.root, 'fixture/archive', tag='asr-unique', keep_dist=True)
            run.assert_not_called()
            self.assertEqual({path: path.read_bytes() for path in original}, original)
            # The unrelated transaction has no ambiguous labels and can resume.
            self.assertTrue(ps.recover_pending(self.root, 'fixture/archive', tag='polished-unrelated'))
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], folder / 'three.json')

    def wait_event(self, path, proc):
        deadline = time.monotonic() + 40
        while not path.exists():
            if proc.poll() is not None:
                stdout, stderr = proc.communicate()
                self.fail(f'Worker ended before handshake ({proc.returncode}): {stdout}\n{stderr}')
            if time.monotonic() > deadline:
                self.fail('Timed out waiting for event file: ' + str(path))
            # The event file, not elapsed time, determines the interleaving.
            time.sleep(0.01)
        return json.loads(path.read_text(encoding='utf-8'))

    def test_real_subprocess_packages_do_not_touch_uploading_assets(self):
        repo = Path(__file__).resolve().parents[1]
        for upload_mode, package_mode in [('baseline', 'baseline'), ('delta', 'delta'), ('baseline', 'delta'), ('delta', 'baseline')]:
            with self.subTest(upload=upload_mode, package=package_mode):
                root = self.root / (upload_mode + '-' + package_mode)
                (root / 'catalog').mkdir(parents=True)
                (root / 'catalog/value.json').write_text('old')
                def start(mode, role):
                    proc = subprocess.Popen([sys.executable, '-c', WORKER, str(repo / 'scripts'), str(repo / 'tests'), str(root), mode, role], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
                    self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
                    return proc
                uploading = start(upload_mode, 'upload')
                before = self.wait_event(root / 'upload-ready.json', uploading)
                other = start(package_mode, 'package')
                stdout, stderr = other.communicate(timeout=40)
                self.assertEqual(other.returncode, 0, stdout + stderr)
                second = json.loads((root / 'package-done.json').read_text(encoding='utf-8'))
                self.assertNotEqual(before['out_dir'], second['out_dir'])
                self.assertNotEqual(before['owner']['run_id'], second['owner']['run_id'])
                for result in (before, second):
                    out = Path(result['out_dir'])
                    self.assertEqual({name: ps.sha256_file(out / name) for name in result['hashes']}, result['hashes'])
                stdout, stderr = uploading.communicate('continue\n', timeout=40)
                self.assertEqual(uploading.returncode, 0, stdout + stderr)
                done = json.loads((root / 'upload-done.json').read_text(encoding='utf-8'))
                self.assertEqual(done['commits'], 1)
                self.assertEqual(done['phase'], 'complete')
                for name, digest in before['hashes'].items():
                    self.assertEqual(ps.sha256_file(Path(before['out_dir']) / name), digest)


if __name__ == '__main__':
    unittest.main()
