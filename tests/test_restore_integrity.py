"""Restore integrity contracts exercised through real SQLite/tar release inputs."""
from contextlib import closing, redirect_stdout, redirect_stderr
import io
import json
import shutil
import sqlite3
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_restore_merge import BASE, DELTA, GROUP, apply, common, make_release, restore

YOUTUBE = 'yt_wujixuanshi'
NEXT = 'asr-delta-2019.01.01-2019.01.02'


class RestoreIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dest = self.root / 'dest'
        self.dest.mkdir()
        self.output = io.StringIO()
        self.stdout = redirect_stdout(self.output)
        self.stderr = redirect_stderr(self.output)
        self.stdout.__enter__()
        self.stderr.__enter__()

    def tearDown(self):
        self.stderr.__exit__(None, None, None)
        self.stdout.__exit__(None, None, None)
        self.tmp.cleanup()
        restore.MANIFEST_PINS.clear()
        restore.RELEASE_ENTRIES.clear()

    def manifest(self, work):
        return json.loads((work / 'MANIFEST.json').read_text(encoding='utf-8'))

    def state(self):
        return json.loads((self.dest / '.weimingzi-restore.json').read_text(encoding='utf-8'))

    def text_asset(self, work, module='asr', group=GROUP, tier='light', name='base-only.txt', text='baseline text'):
        prefixes = {'asr': f'data/transcripts/{group}', 'polished': f'data/polished/{group}',
                    'archive': f'data/archive/{"bilibili" if group == GROUP else "youtube"}/{group}'}
        rel = prefixes[module] + '/' + name
        archive = work / (group + '-' + tier + '-' + name + '.tar.gz')
        data = text.encode('utf-8')
        with tarfile.open(archive, 'w:gz') as tar:
            member = tarfile.TarInfo(rel)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        manifest = self.manifest(work)
        manifest['assets'].append({'name': archive.name, 'module': module, 'group': group,
            'tier': tier, 'kind': 'text+srt' if module == 'asr' else 'markdown',
            'sha256': common.sha256_file(archive),
            'files': 1, 'raw_bytes': len(data), 'archive_bytes': archive.stat().st_size})
        common.atomic_write_json(work / 'MANIFEST.json', manifest)
        return rel

    def add_youtube_row(self, work, title):
        with closing(sqlite3.connect(work / 'input.db')) as con, con:
            con.execute('INSERT INTO media_items(source_group,video_id,video_path,title) VALUES (?,?,?,?)',
                        (YOUTUBE, 'YT1', 'data/youtube', title))
        manifest = self.manifest(work)
        rel = ('data/db/deltas/' + ('first.db' if manifest['sequence'] == 1 else 'second.db')
               if manifest['release_type'] == 'delta' else 'data/db/asr_pipeline.db')
        with tarfile.open(work / 'db.tar.gz', 'w:gz') as tar:
            tar.add(work / 'input.db', arcname=rel)
        asset = manifest['assets'][0]
        asset.update(sha256=common.sha256_file(work / 'db.tar.gz'),
                     raw_bytes=(work / 'input.db').stat().st_size,
                     archive_bytes=(work / 'db.tar.gz').stat().st_size)
        common.atomic_write_json(work / 'MANIFEST.json', manifest)

    def chain(self, module='asr', two_groups=False):
        tags = [tag.replace('asr-', module + '-', 1) for tag in (BASE, DELTA, NEXT)]
        works = [self.root / tag for tag in tags]
        make_release(works[0], tags[0], module=module)
        make_release(works[1], tags[1], 'new', 'delta', 2, 'first.db', module)
        manifest = make_release(works[2], tags[2], 'newest', 'delta', 2, 'second.db', module)
        manifest.update(parent_tag=tags[1], sequence=2)
        common.atomic_write_json(works[2] / 'MANIFEST.json', manifest)
        for work in works:
            (work / 'SHA256SUMS.txt').write_text('', encoding='utf-8')
        if two_groups:
            for work, title in zip(works, ('old', 'new', 'newest')):
                self.add_youtube_row(work, title)
        return works, tags

    def titles(self):
        with closing(sqlite3.connect(restore.main_database_path(self.dest, 'asr'))) as con:
            return dict(con.execute('SELECT source_group,title FROM media_items'))

    def assert_scope_only(self, tag, groups, preset):
        scopes = self.state()['releases'][tag]['scopes']
        self.assertTrue(scopes)
        self.assertEqual({scope['preset'] for scope in scopes}, {preset})
        self.assertTrue(all(set(scope['groups']) == set(groups) for scope in scopes))

    def test_missing_baseline_text_across_two_deltas_blocks_each_stream_before_promotion(self):
        for module in ('asr', 'archive', 'polished'):
            with self.subTest(module=module):
                self.dest = self.root / ('dest-' + module)
                self.dest.mkdir()
                works, tags = self.chain(module)
                rel = self.text_asset(works[0], module)
                apply(works[0], self.dest, preset='full')
                apply(works[1], self.dest, preset='full')
                (self.dest / rel).unlink()
                main = restore.main_database_path(self.dest, module)
                before_db = common.sha256_file(main)
                before_releases = self.state()['releases']
                with self.assertRaises((RuntimeError, ValueError)):
                    apply(works[2], self.dest, preset='full')
                self.assertEqual(self.state()['releases'], before_releases)
                self.assertNotIn(tags[2], self.state()['releases'])
                self.assertFalse((self.dest / 'data/db/deltas/second.db').exists())
                self.assertEqual(common.sha256_file(main), before_db)

    def test_db_scope_ignores_missing_unrelated_baseline_text(self):
        works, tags = self.chain()
        rel = self.text_asset(works[0])
        apply(works[0], self.dest, preset='full')
        apply(works[1], self.dest, preset='full')
        (self.dest / rel).unlink()
        self.assertEqual(apply(works[2], self.dest, preset='db').status, 'applied')
        self.assertIn(tags[2], self.state()['releases'])
        self.assertEqual(self.titles()[GROUP], 'newest')

    def test_single_group_ignores_missing_other_group_asset(self):
        works, tags = self.chain(two_groups=True)
        rel = self.text_asset(works[0], group=GROUP)
        self.text_asset(works[0], group=YOUTUBE)
        apply(works[0], self.dest, preset='full')
        apply(works[1], self.dest, preset='full')
        (self.dest / rel).unlink()
        self.assertEqual(apply(works[2], self.dest, groups=[YOUTUBE], preset='full').status, 'applied')
        self.assertEqual(self.titles(), {GROUP: 'new', YOUTUBE: 'newest'})
        self.assert_scope_only(tags[2], [YOUTUBE], 'full')

    def test_same_path_update_and_empty_delta_keep_valid_dependency(self):
        works, tags = self.chain()
        rel = self.text_asset(works[0])
        self.text_asset(works[1], name='base-only.txt', text='updated')
        manifest = self.manifest(works[2])
        manifest['assets'] = []
        common.atomic_write_json(works[2] / 'MANIFEST.json', manifest)
        for work in works:
            self.assertEqual(apply(work, self.dest).status, 'applied')
        self.assertEqual((self.dest / rel).read_text(), 'updated')
        self.assertIn(tags[2], self.state()['releases'])

    def test_empty_delta_rejects_missing_or_invalid_main_database_in_each_stream(self):
        tables = {'asr': 'media_items', 'archive': 'videos', 'polished': 'polished_documents'}
        for module, table in tables.items():
            for failure in ('missing', 'invalid-schema'):
                with self.subTest(module=module, failure=failure):
                    fixture_root = self.root
                    self.root = fixture_root / (module + '-' + failure)
                    self.root.mkdir()
                    self.dest = self.root / 'dest'
                    self.dest.mkdir()
                    try:
                        works, tags = self.chain(module)
                        manifest = self.manifest(works[2])
                        manifest['assets'] = []
                        common.atomic_write_json(works[2] / 'MANIFEST.json', manifest)
                        apply(works[0], self.dest)
                        apply(works[1], self.dest)
                        main = restore.main_database_path(self.dest, module)
                        if failure == 'missing':
                            main.unlink()
                            before_db = None
                        else:
                            with closing(sqlite3.connect(main)) as con, con:
                                con.execute('DROP TABLE ' + table)
                            before_db = common.sha256_file(main)
                        before_releases = self.state()['releases']
                        with self.assertRaises((RuntimeError, ValueError)):
                            apply(works[2], self.dest)
                        self.assertEqual(self.state()['releases'], before_releases)
                        self.assertNotIn(tags[2], self.state()['releases'])
                        self.assertFalse((self.dest / 'data/db/deltas/second.db').exists())
                        if before_db is None:
                            self.assertFalse(main.exists())
                        else:
                            self.assertEqual(common.sha256_file(main), before_db)
                    finally:
                        self.root = fixture_root

    def test_main_database_symlink_escape_never_changes_external_database(self):
        works, tags = self.chain()
        apply(works[0], self.dest)
        apply(works[1], self.dest)
        main = restore.main_database_path(self.dest, 'asr')
        external = self.root / 'external.db'
        shutil.copy2(main, external)
        before_external = common.sha256_file(external)
        main.unlink()
        try:
            main.symlink_to(external)
        except (OSError, NotImplementedError) as exc:
            self.skipTest('Host does not permit database symlinks: ' + str(exc))
        before_releases = self.state()['releases']
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest)
        self.assertEqual(common.sha256_file(external), before_external)
        with closing(sqlite3.connect(external)) as con:
            self.assertEqual(con.execute('SELECT title FROM media_items').fetchall(), [('new',)])
        self.assertTrue(main.is_symlink())
        self.assertFalse((self.dest / 'data/db/deltas/second.db').exists())
        self.assertEqual(self.state()['releases'], before_releases)
        self.assertNotIn(tags[2], self.state()['releases'])

    def test_old_delta_partial_replay_discards_wide_scope_and_descendants(self):
        works, tags = self.chain(two_groups=True)
        for work in works:
            apply(work, self.dest, preset='full')
        apply(works[1], self.dest, preset='full', groups=[YOUTUBE])
        self.assertEqual(self.titles(), {GROUP: 'newest', YOUTUBE: 'new'})
        self.assertTrue((self.dest / 'data/db/deltas/second.db').is_file())
        self.assertNotIn(tags[2], self.state()['releases'])
        self.assert_scope_only(tags[1], [YOUTUBE], 'full')
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest, online=True, preset='full', groups=[GROUP])
        # Replay the whole required range; retained physical rows alone were not proof.
        for work in works:
            apply(work, self.dest, preset='full')
        self.assertEqual(self.titles(), {GROUP: 'newest', YOUTUBE: 'newest'})

    def test_old_delta_full_to_narrow_preset_replay_discards_old_proof(self):
        for preset in ('db', 'light'):
            with self.subTest(preset=preset):
                self.dest = self.root / ('dest-' + preset)
                self.dest.mkdir()
                # Each subtest needs independent release fixtures.
                fixture_root = self.root
                self.root = fixture_root / preset
                self.root.mkdir()
                try:
                    works, tags = self.chain()
                    rel = self.text_asset(works[1], tier='images', name='cover.txt')
                    for work in works:
                        apply(work, self.dest, preset='full')
                    apply(works[1], self.dest, preset=preset)
                    self.assertEqual(self.titles()[GROUP], 'new')
                    self.assertTrue((self.dest / rel).is_file())
                    self.assertNotIn(tags[2], self.state()['releases'])
                    self.assert_scope_only(tags[1], [GROUP, YOUTUBE], preset)
                    with self.assertRaises((RuntimeError, ValueError)):
                        apply(works[2], self.dest, online=True, preset='full')
                finally:
                    self.root = fixture_root

    def test_partial_shared_baseline_replay_invalidates_all_old_group_proof(self):
        works, tags = self.chain(two_groups=True)
        for work in works:
            apply(work, self.dest, preset='full')
        apply(works[0], self.dest, preset='full', groups=[YOUTUBE])
        self.assertEqual(self.titles(), {GROUP: 'old', YOUTUBE: 'old'})
        self.assertEqual(set(self.state()['releases']), {tags[0]})
        self.assert_scope_only(tags[0], [YOUTUBE], 'full')
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[1], self.dest, online=True, preset='full', groups=[GROUP])

    def test_new_baseline_tag_invalidates_old_stream_chain_and_blocks_its_successor(self):
        works, tags = self.chain()
        other_tag = BASE.replace('asr-', 'archive-', 1)
        other = self.root / other_tag
        make_release(other, tag=other_tag, module='archive')
        apply(other, self.dest)
        apply(works[0], self.dest)
        apply(works[1], self.dest)
        self.assertEqual(self.titles()[GROUP], 'new')
        replacement_tag = 'asr-base-2021.01.01-2021.01.02'
        replacement = self.root / replacement_tag
        make_release(replacement, tag=replacement_tag, title='replacement baseline')
        apply(replacement, self.dest)
        self.assertEqual(self.titles()[GROUP], 'replacement baseline')
        releases = self.state()['releases']
        self.assertNotIn(tags[0], releases)
        self.assertNotIn(tags[1], releases)
        self.assertIn(replacement_tag, releases)
        self.assertIn(other_tag, releases)
        before_db = common.sha256_file(restore.main_database_path(self.dest, 'asr'))
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest, online=True)
        self.assertEqual(self.state()['releases'], releases)
        self.assertNotIn(tags[2], self.state()['releases'])
        self.assertFalse((self.dest / 'data/db/deltas/second.db').exists())
        self.assertEqual(common.sha256_file(restore.main_database_path(self.dest, 'asr')), before_db)
        self.assertEqual(self.titles()[GROUP], 'replacement baseline')

    def test_interrupted_partial_replay_has_no_stale_success_before_or_after_db_commit(self):
        for after_commit in (False, True):
            with self.subTest(after_commit=after_commit):
                fixture_root = self.root
                self.root = fixture_root / str(after_commit)
                self.root.mkdir()
                self.dest = self.root / 'dest'
                self.dest.mkdir()
                try:
                    works, tags = self.chain(two_groups=True)
                    for work in works:
                        apply(work, self.dest, preset='full')
                    real_merge = restore.merge_delta_sqlite_db

                    def interrupted_merge(*args, **kwargs):
                        if after_commit:
                            real_merge(*args, **kwargs)
                        raise OSError('injected merge interruption')

                    with patch.object(restore, 'merge_delta_sqlite_db', side_effect=interrupted_merge):
                        with self.assertRaises(OSError):
                            apply(works[1], self.dest, preset='full', groups=[YOUTUBE])
                    state = self.state()
                    self.assertNotIn(tags[1], state['releases'])
                    self.assertNotIn(tags[2], state['releases'])
                    self.assertEqual(state['in_progress']['tag'], tags[1])
                    self.assertEqual(self.titles(), {GROUP: 'newest', YOUTUBE: 'new' if after_commit else 'newest'})
                    self.assertTrue((self.dest / 'data/db/deltas/first.db').is_file())
                    with self.assertRaises((RuntimeError, ValueError)):
                        apply(works[1], self.dest, preset='full', groups=[GROUP])
                    for _ in range(2):
                        self.assertEqual(apply(works[1], self.dest, preset='full', groups=[YOUTUBE]).status, 'applied')
                        self.assert_scope_only(tags[1], [YOUTUBE], 'full')
                    self.assertNotIn('in_progress', self.state())
                    self.assertEqual(self.titles(), {GROUP: 'newest', YOUTUBE: 'new'})
                finally:
                    self.root = fixture_root

    def test_symlink_ancestor_file_escape_blocks_delta_before_promotion(self):
        works, tags = self.chain()
        rel = self.text_asset(works[0])
        apply(works[0], self.dest)
        apply(works[1], self.dest)
        target = self.dest / rel
        outside = self.root / 'outside.txt'
        outside.write_text('external', encoding='utf-8')
        target.unlink()
        try:
            target.symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            self.skipTest('Host does not permit file symlinks: ' + str(exc))
        before = self.titles()
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest)
        self.assertEqual(self.titles(), before)
        self.assertFalse((self.dest / 'data/db/deltas/second.db').exists())
        self.assertNotIn(tags[2], self.state()['releases'])
        self.assertEqual(outside.read_text(), 'external')

    def legacy_destination(self, evidence=True):
        works, tags = self.chain()
        rel = self.text_asset(works[0])
        apply(works[0], self.dest, preset='full')
        apply(works[1], self.dest, preset='full')
        current = self.state()
        fields = ('manifest_sha256', 'scopes', 'assets', 'files', 'sequence',
                  'db_schema_version', 'base_tag', 'parent_tag')
        legacy = {'schema_version': 1, 'releases': {
            tag: {key: value for key, value in record.items() if key in fields}
            for tag, record in current['releases'].items()}}
        # Copy just restored data into a fresh destination: no new local evidence cache.
        fresh = self.root / 'legacy-dest'
        fresh.mkdir()
        shutil.copytree(self.dest / 'data', fresh / 'data')
        self.dest = fresh
        common.atomic_write_json(self.dest / '.weimingzi-restore.json', legacy)
        if not evidence:
            # A manifest alone does not establish the actual extracted members.
            isolated = self.root / 'isolated' / tags[2]
            shutil.copytree(works[2], isolated)
            for work, tag in zip(works[:2], tags[:2]):
                metadata_only = isolated.parent / tag
                metadata_only.mkdir()
                shutil.copy2(work / 'MANIFEST.json', metadata_only / 'MANIFEST.json')
            works[2] = isolated
        return works, tags, rel, legacy

    def assert_legacy_backup(self, legacy):
        backups = [path for path in self.dest.glob('.weimingzi-restore.json*')
                   if path.name != '.weimingzi-restore.json' and path.is_file()]
        self.assertTrue(backups, 'Migration must preserve the original v1 ledger')
        self.assertTrue(any(json.loads(path.read_text(encoding='utf-8')) == legacy for path in backups))

    def test_v1_state_with_verified_cached_archives_upgrades_and_checks_ancestors(self):
        works, tags, rel, legacy = self.legacy_destination()
        self.assertEqual(apply(works[2], self.dest, preset='full').status, 'applied')
        self.assertEqual(self.state()['schema_version'], 2)
        self.assert_legacy_backup(legacy)
        self.assertIn(tags[2], self.state()['releases'])
        (self.dest / rel).unlink()
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest, preset='full')
        self.assertEqual(self.titles()[GROUP], 'newest')

    def test_v1_state_without_archive_evidence_stops_then_allows_baseline_replay(self):
        works, tags, rel, legacy = self.legacy_destination(evidence=False)
        before = self.titles()
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest, preset='full')
        self.assertEqual(self.titles(), before)
        self.assert_legacy_backup(legacy)
        self.assertNotIn(tags[2], self.state()['releases'])
        self.assertTrue((self.dest / rel).is_file())
        self.assertFalse((self.dest / 'data/db/deltas/second.db').exists())
        for work in works:
            self.assertEqual(apply(work, self.dest, preset='full').status, 'applied')
        self.assertEqual(self.state()['schema_version'], 2)
        self.assertEqual(self.titles()[GROUP], 'newest')

    def test_v1_scope_history_migrates_only_intersection_then_full_chain_can_replay(self):
        works, tags, rel, legacy = self.legacy_destination()
        for record in legacy['releases'].values():
            full = record['scopes'][0]
            narrow = {**full, 'groups': [YOUTUBE]}
            # Old lists tracked first appearance, not which scope ran last.
            record['scopes'] = [narrow, full]
        common.atomic_write_json(self.dest / '.weimingzi-restore.json', legacy)
        before_db = common.sha256_file(restore.main_database_path(self.dest, 'asr'))
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest, online=True, preset='full')
        self.assertEqual(self.state()['schema_version'], 2)
        self.assert_legacy_backup(legacy)
        for tag in tags[:2]:
            self.assert_scope_only(tag, [YOUTUBE], 'full')
        self.assertNotIn(tags[2], self.state()['releases'])
        self.assertFalse((self.dest / 'data/db/deltas/second.db').exists())
        self.assertEqual(common.sha256_file(restore.main_database_path(self.dest, 'asr')), before_db)
        self.assertEqual(apply(works[2], self.dest, online=True, preset='full', groups=[YOUTUBE]).status, 'applied')
        for work in works:
            self.assertEqual(apply(work, self.dest, preset='full').status, 'applied')
        for tag in tags:
            self.assert_scope_only(tag, [GROUP, YOUTUBE], 'full')
        self.assertEqual(self.titles()[GROUP], 'newest')

    def test_bootstrap_rejects_v1_and_v2_narrowed_completion_proof(self):
        import package_delta
        works, tags, rel, legacy = self.legacy_destination()
        repo = self.root / 'bootstrap-repo'
        catalog = repo / 'catalog'
        catalog.mkdir(parents=True)
        entries = []
        for sequence, work in enumerate(works[:2]):
            manifest = self.manifest(work)
            entry = {'tag': manifest['tag'], 'manifest_sha256': common.sha256_file(work / 'MANIFEST.json')}
            if sequence:
                entry.update(base_tag=tags[0], parent_tag=tags[0], sequence=sequence)
            entries.append(entry)
        common.atomic_write_json(catalog / 'releases.json', {'schema_version': 1,
            'streams': {'asr': {'base': entries[0], 'deltas': entries[1:]}}})
        index_path = catalog / 'items_asr.jsonl'
        index_path.write_text('original index bytes\n', encoding='utf-8')
        before = common.sha256_file(index_path)
        with patch.object(package_delta, 'detect_asr_delta', side_effect=AssertionError('Unproven source reached fingerprint detection')):
            with self.assertRaises(ValueError):
                package_delta.bootstrap_indexes(self.dest, repo, {'asr'})
            self.assertEqual(self.state(), legacy)
            self.assertEqual(common.sha256_file(index_path), before)
            apply(works[1], self.dest, preset='full', groups=[YOUTUBE])
            self.assertEqual(self.state()['schema_version'], 2)
            self.assert_scope_only(tags[1], [YOUTUBE], 'full')
            with self.assertRaises(ValueError):
                package_delta.bootstrap_indexes(self.dest, repo, {'asr'})
            self.assertEqual(common.sha256_file(index_path), before)

    def test_v1_multiple_baseline_roots_cannot_prove_current_database_owner(self):
        works, tags = self.chain()
        for work in works[:2]:
            apply(work, self.dest, preset='full')
        old_records = self.state()['releases']
        replacement_tag = 'asr-base-2021.01.01-2021.01.02'
        replacement = self.root / replacement_tag
        make_release(replacement, tag=replacement_tag, title='replacement baseline')
        apply(replacement, self.dest, preset='full')
        records = {**old_records, **self.state()['releases']}
        fields = ('manifest_sha256', 'scopes', 'assets', 'files', 'sequence',
                  'db_schema_version', 'base_tag', 'parent_tag')
        legacy = {'schema_version': 1, 'releases': {
            tag: {key: value for key, value in record.items() if key in fields}
            for tag, record in records.items()}}
        common.atomic_write_json(self.dest / '.weimingzi-restore.json', legacy)
        before = common.sha256_file(restore.main_database_path(self.dest, 'asr'))
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest, online=True, preset='full')
        self.assertEqual(self.state()['schema_version'], 2)
        self.assert_legacy_backup(legacy)
        self.assertNotIn(tags[2], self.state()['releases'])
        self.assertFalse((self.dest / 'data/db/deltas/second.db').exists())
        self.assertEqual(common.sha256_file(restore.main_database_path(self.dest, 'asr')), before)
        self.assertEqual(self.titles()[GROUP], 'replacement baseline')
        # Explicit replay establishes a single owner again.
        for work in works:
            self.assertEqual(apply(work, self.dest, preset='full').status, 'applied')
        self.assertEqual(self.titles()[GROUP], 'newest')
        self.assertNotIn(replacement_tag, self.state()['releases'])

    def test_v1_in_progress_preserves_same_release_scope_requirement(self):
        works, tags, rel, legacy = self.legacy_destination()
        legacy['in_progress'] = {'tag': tags[1],
            'manifest_sha256': common.sha256_file(works[1] / 'MANIFEST.json'),
            'scope': legacy['releases'][tags[1]]['scopes'][0], 'step': 'apply'}
        legacy['releases'].pop(tags[1])
        common.atomic_write_json(self.dest / '.weimingzi-restore.json', legacy)
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[2], self.dest, preset='full')
        pending = self.state()['in_progress']
        self.assertEqual(pending['tag'], tags[1])
        self.assertEqual(pending['scope'], legacy['in_progress']['scope'])
        with self.assertRaises((RuntimeError, ValueError)):
            apply(works[1], self.dest, preset='db')
        self.assertEqual(apply(works[1], self.dest, preset='full').status, 'applied')
        self.assertEqual(self.state()['schema_version'], 2)
        self.assertNotIn('in_progress', self.state())
        self.assertEqual(apply(works[2], self.dest, preset='full').status, 'applied')


if __name__ == '__main__':
    unittest.main()
