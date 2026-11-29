"""Real tiny SQLite/tar fixtures for transactional and replay restore contracts."""
import io
from contextlib import closing
import json
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import archive_common as common
import restore

GROUP = 'bili_23191782'
BASE = 'asr-base-2020.01.01-2020.01.02'
DELTA = 'asr-delta-2018.01.01-2018.01.02'


def asr_db(path, title='old', extra=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con, con:
        con.execute('CREATE TABLE media_items(id INTEGER PRIMARY KEY, source_group TEXT,video_id TEXT,video_path TEXT,title TEXT' + (',extra TEXT' if extra else '') + ',UNIQUE(source_group,video_id))')
        con.execute('INSERT INTO media_items(source_group,video_id,video_path,title) VALUES (?,?,?,?)', (GROUP, 'BV1', 'data/video', title))


def archive_db(path, new=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con, con:
        con.executescript('''CREATE TABLE videos(id INTEGER PRIMARY KEY,target_id TEXT,video_id TEXT,title TEXT,UNIQUE(target_id,video_id));
        CREATE TABLE comments(id INTEGER PRIMARY KEY,target_id TEXT,carrier_kind TEXT,oid TEXT,rpid TEXT,content TEXT,UNIQUE(target_id,carrier_kind,oid,rpid));
        CREATE VIRTUAL TABLE search_fts USING fts5(target_id,kind,item_id,body);''')
        con.execute('INSERT INTO videos VALUES(1,?,?,?)', (GROUP, 'BV1', 'new' if new else 'old'))
        if not new:
            con.execute('INSERT INTO comments VALUES(1,?,?,?,?,?)', (GROUP, 'video', '42', 'r1', 'obsolete comment'))
            con.execute('INSERT INTO search_fts VALUES(?,?,?,?)', (GROUP, 'comment', 'video:42:r1', 'obsolete comment'))
        con.execute('INSERT INTO search_fts VALUES(?,?,?,?)', (GROUP, 'video', 'BV1', 'new title' if new else 'old title'))


def make_release(work, tag=BASE, title='old', release_type='base', version=1):
    work.mkdir(parents=True, exist_ok=True)
    db = work / 'input.db'
    asr_db(db, title)
    rel = 'data/db/asr_pipeline.db' if release_type == 'base' else 'data/db/deltas/delta.db'
    archive = work / 'db.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        tar.add(db, arcname=rel)
    asset = {'name': archive.name, 'module': 'asr', 'group': '_meta', 'tier': 'light', 'kind': 'sqlite-db',
             'sha256': common.sha256_file(archive), 'files': 1, 'raw_bytes': db.stat().st_size, 'archive_bytes': archive.stat().st_size}
    manifest = {'schema_version': version, 'tag': tag, 'modules': ['asr'], 'release_type': release_type, 'assets': [asset]}
    if release_type == 'delta':
        manifest.update(base_tag=BASE, parent_tag=BASE, sequence=1)
    if version == 2:
        changes = work / 'CHANGES.jsonl'
        changes.write_text('', encoding='utf-8')
        manifest.update(db_schema_version=1, changes={'name': changes.name, 'sha256': common.sha256_file(changes)})
    common.atomic_write_json(work / 'MANIFEST.json', manifest)
    return manifest


def apply(work, dest, online=False, preset='light', groups=None):
    manifest = json.loads((work / 'MANIFEST.json').read_text())
    return restore.restore_single_release(repo='o/r', tag=manifest['tag'], work_dir=work, dest_dir=dest,
        preset=preset, groups=groups, modules=None, tiers=None, online=online, skip_verify=False, list_only=False)


class RestoreMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dest = self.root / 'dest'
        self.dest.mkdir()

    def tearDown(self):
        self.tmp.cleanup()
        restore.MANIFEST_PINS.clear()
        restore.RELEASE_ENTRIES.clear()

    def test_asr_replace_and_replay(self):
        asr_db(self.dest / 'data/db/asr_pipeline.db')
        asr_db(self.dest / 'data/db/deltas/delta.db', 'new')
        for _ in range(2):
            restore.merge_delta_sqlite_db('data/db/deltas/delta.db', self.dest, 'asr')
        with closing(sqlite3.connect(self.dest / 'data/db/asr_pipeline.db')) as con, con:
            self.assertEqual(con.execute('SELECT title FROM media_items').fetchall(), [('new',)])

    def test_foreign_creator_database_rejected_before_merge(self):
        base = self.dest / 'data/db/asr_pipeline.db'
        incoming = self.dest / 'data/db/deltas/delta.db'
        asr_db(base)
        asr_db(incoming, 'new')
        with closing(sqlite3.connect(incoming)) as con, con:
            con.execute("UPDATE media_items SET source_group='private_creator'")
        before = common.sha256_file(base)
        with self.assertRaisesRegex(ValueError, 'Unexpected creator'):
            restore.merge_delta_sqlite_db('data/db/deltas/delta.db', self.dest, 'asr')
        self.assertEqual(common.sha256_file(base), before)

    def test_legacy_v1_pipeline_runs_allows_null_source_group_only(self):
        db = self.dest / 'data/db/asr_pipeline.db'
        asr_db(db)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE pipeline_runs(id INTEGER PRIMARY KEY, run_type TEXT, source_group TEXT)")
            con.execute("INSERT INTO pipeline_runs(run_type, source_group) VALUES ('transcribe', NULL), ('extract', ?)", (GROUP,))
        restore.validate_sqlite(db, 'asr')
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("INSERT INTO pipeline_runs(run_type, source_group) VALUES ('extract', 'private_creator')")
        with self.assertRaisesRegex(ValueError, 'Unexpected creator'):
            restore.validate_sqlite(db, 'asr')

    def test_schema_mismatch_rolls_back(self):
        asr_db(self.dest / 'data/db/asr_pipeline.db')
        asr_db(self.dest / 'data/db/deltas/delta.db', 'new', extra=True)
        before = common.sha256_file(self.dest / 'data/db/asr_pipeline.db')
        with self.assertRaisesRegex(ValueError, 'Incompatible'):
            restore.merge_delta_sqlite_db('data/db/deltas/delta.db', self.dest, 'asr')
        self.assertEqual(common.sha256_file(self.dest / 'data/db/asr_pipeline.db'), before)

    def test_archive_empty_comment_carrier_and_fts_replacement(self):
        archive_db(self.dest / 'data/db/biliyt.db')
        archive_db(self.dest / 'data/db/deltas/delta.db', new=True)
        with closing(sqlite3.connect(self.dest / 'data/db/biliyt.db')) as con, con:
            con.execute('INSERT INTO search_fts VALUES(?,?,?,?)', (GROUP, 'subtitle', 'BV1', 'obsolete subtitle'))
        changes = [{'entity_key': f'{GROUP}:comments:video:42', 'operation': 'update'}]
        for _ in range(2):
            restore.merge_delta_sqlite_db('data/db/deltas/delta.db', self.dest, 'archive', changes)
        with closing(sqlite3.connect(self.dest / 'data/db/biliyt.db')) as con, con:
            self.assertEqual(con.execute('SELECT count(*) FROM comments').fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT count(*) FROM search_fts WHERE search_fts MATCH 'obsolete'").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT body FROM search_fts").fetchall(), [('new title',)])

    def test_mid_merge_error_rolls_back_comment_deletion_and_video_update(self):
        archive_db(self.dest / 'data/db/biliyt.db')
        archive_db(self.dest / 'data/db/deltas/delta.db', new=True)
        with closing(sqlite3.connect(self.dest / 'data/db/biliyt.db')) as con, con:
            con.execute("CREATE TRIGGER fail BEFORE INSERT ON videos BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
            restore.merge_delta_sqlite_db('data/db/deltas/delta.db', self.dest, 'archive', [{'entity_key': f'{GROUP}:comments:video:42'}])
        with closing(sqlite3.connect(self.dest / 'data/db/biliyt.db')) as con, con:
            self.assertEqual(con.execute('SELECT title FROM videos').fetchall(), [('old',)])
            self.assertEqual(con.execute('SELECT count(*) FROM comments').fetchone()[0], 1)

    def test_offline_base_delta_state_and_repeat(self):
        base = self.root / 'base'; delta = self.root / 'delta'
        make_release(base)
        make_release(delta, DELTA, 'new', 'delta', 2)
        for _ in range(2):
            apply(base, self.dest)
            apply(delta, self.dest)
        state = json.loads((self.dest / '.weimingzi-restore.json').read_text())
        self.assertEqual(set(state['releases']), {BASE, DELTA})
        self.assertEqual(state['releases'][DELTA]['scopes'][0]['preset'], 'light')
        self.assertNotIn('in_progress', state)
        with closing(sqlite3.connect(self.dest / 'data/db/asr_pipeline.db')) as con, con:
            self.assertEqual(con.execute('SELECT title FROM media_items').fetchall(), [('new',)])

    def test_explicit_online_delta_checks_parent_scope(self):
        work = self.root / 'delta'
        make_release(work, DELTA, 'new', 'delta')
        (work / 'SHA256SUMS.txt').write_text('')
        with self.assertRaisesRegex(RuntimeError, 'Required restore plan'):
            apply(work, self.dest, online=True)
        self.assertFalse((self.dest / 'data').exists())

    def test_partial_parent_is_not_full(self):
        base = self.root / 'base'; delta = self.root / 'delta'
        make_release(base); make_release(delta, DELTA, 'new', 'delta')
        apply(base, self.dest, groups=[GROUP])
        (delta / 'SHA256SUMS.txt').write_text('')
        with self.assertRaisesRegex(RuntimeError, 'matching preset/groups'):
            apply(delta, self.dest, online=True, preset='full')

    def test_standalone_offline_delta_saved_but_not_completed(self):
        work = self.root / 'delta'
        make_release(work, DELTA, 'new', 'delta')
        apply(work, self.dest)
        state = json.loads((self.dest / '.weimingzi-restore.json').read_text())
        self.assertNotIn(DELTA, state['releases'])
        self.assertTrue((self.dest / 'data/db/deltas/delta.db').exists())

    def test_failure_retains_in_progress_for_replay(self):
        work = self.root / 'base'
        make_release(work)
        real_replace = restore.os.replace
        def replace(source, destination):
            if str(destination).endswith('asr_pipeline.db'):
                raise OSError('injected apply interruption')
            return real_replace(source, destination)
        with patch.object(restore.os, 'replace', side_effect=replace), self.assertRaises(OSError):
            apply(work, self.dest)
        state = json.loads((self.dest / '.weimingzi-restore.json').read_text())
        self.assertEqual(state['in_progress']['step'], 'apply')
        self.assertNotIn(BASE, state['releases'])
        apply(work, self.dest)
        self.assertNotIn('in_progress', json.loads((self.dest / '.weimingzi-restore.json').read_text()))

    def test_noop_delta_preserves_selected_dependency_chain(self):
        base = self.root / 'base'; delta = self.root / 'delta'; next_delta = self.root / 'next'
        make_release(base)
        value = make_release(delta, DELTA, 'ignored', 'delta', 2)
        value['assets'] = []
        common.atomic_write_json(delta / 'MANIFEST.json', value)
        next_tag = 'asr-delta-2019.01.01-2019.01.02'
        value = make_release(next_delta, next_tag, 'new', 'delta', 2)
        value.update(parent_tag=DELTA, sequence=2)
        common.atomic_write_json(next_delta / 'MANIFEST.json', value)
        apply(base, self.dest); apply(delta, self.dest); apply(next_delta, self.dest)
        self.assertIn(next_tag, restore.load_restore_state(self.dest / '.weimingzi-restore.json')['releases'])

    def test_future_manifest_fails_before_state_or_data(self):
        work = self.root / 'base'
        manifest = make_release(work)
        manifest['schema_version'] = 99
        common.atomic_write_json(work / 'MANIFEST.json', manifest)
        with self.assertRaises(ValueError):
            apply(work, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_full_parent_satisfies_db_only_delta(self):
        base = self.root / 'base'; delta = self.root / 'delta'
        make_release(base); make_release(delta, DELTA, 'new', 'delta')
        apply(base, self.dest, preset='full')
        (delta / 'SHA256SUMS.txt').write_text('')
        apply(delta, self.dest, online=True, preset='db')
        self.assertIn(DELTA, restore.load_restore_state(self.dest / '.weimingzi-restore.json')['releases'])

    def test_interrupted_base_replay_invalidates_descendant_and_blocks_other_command(self):
        base = self.root / 'base'; delta = self.root / 'delta'
        make_release(base); make_release(delta, DELTA, 'new', 'delta')
        apply(base, self.dest); apply(delta, self.dest)
        real_replace = restore.os.replace
        def replace(source, destination):
            if str(destination).endswith('asr_pipeline.db'):
                raise OSError('injected')
            return real_replace(source, destination)
        with patch.object(restore.os, 'replace', side_effect=replace), self.assertRaises(OSError):
            apply(base, self.dest)
        state = restore.load_restore_state(self.dest / '.weimingzi-restore.json')
        self.assertNotIn(DELTA, state['releases'])
        with self.assertRaisesRegex(RuntimeError, 'Resume interrupted release'):
            apply(delta, self.dest)
        with self.assertRaisesRegex(RuntimeError, 'same preset'):
            apply(base, self.dest, preset='full')
        apply(base, self.dest); apply(delta, self.dest)

    def test_restore_state_schema_and_immutable_digest(self):
        work = self.root / 'base'; make_release(work)
        state_path = self.dest / '.weimingzi-restore.json'
        common.atomic_write_json(state_path, {'schema_version': 99, 'releases': {}})
        with self.assertRaises(ValueError):
            apply(work, self.dest)
        common.atomic_write_json(state_path, {'schema_version': 1, 'releases': {}})
        apply(work, self.dest)
        value = json.loads((work / 'MANIFEST.json').read_text())
        value['created_at_utc'] = 'different'
        common.atomic_write_json(work / 'MANIFEST.json', value)
        with self.assertRaisesRegex(ValueError, 'immutable release'):
            apply(work, self.dest)

    def test_staging_rejects_foreign_group_and_traversal(self):
        asset = {'name': 'test.tar.gz', 'module': 'asr', 'group': GROUP, 'kind': 'text+srt'}
        with self.assertRaises(ValueError):
            restore.validate_asset_paths(['data/transcripts/yt_wujixuanshi/x.txt'], asset, 'base')
        archive = self.root / 'bad.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            item = tarfile.TarInfo('../escape'); item.size = 1
            tar.addfile(item, io.BytesIO(b'x'))
        with self.assertRaises(RuntimeError):
            restore.safe_extract_tar_gz(archive, self.dest)
        self.assertFalse((self.root / 'escape').exists())

    def test_manifest_pin_is_mandatory_even_skip_verify(self):
        work = self.root / 'base'
        make_release(work)
        restore.MANIFEST_PINS[BASE] = '0' * 64
        with self.assertRaisesRegex(RuntimeError, 'SHA-256 mismatch'):
            apply(work, self.dest)
        self.assertFalse((self.dest / 'data').exists())


if __name__ == '__main__':
    unittest.main()
