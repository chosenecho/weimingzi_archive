"""Offline export/snapshot contracts; never opens configured upstream paths."""
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import export_policy as policy
import source_snapshot as snapshots
import package_asr as asr
import package_archive as archive

GROUP = "bili_23191782"


class ExportSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def sql(self, name="input.db"):
        path = self.root / name
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE test (content TEXT)")
            conn.execute("INSERT INTO test VALUES ('original')")
            conn.commit()
        return path

    def text(self, name="input.txt", text="public transcript"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def asr_source(self):
        root = self.root / "asr"
        transcripts = root / "data" / "transcripts" / GROUP
        transcripts.mkdir(parents=True)
        name = "2026-01-01 - public"
        for ext in (".txt", ".srt"):
            (transcripts / (name + ext)).write_text("public transcript", encoding="utf-8")
        (transcripts / (name + ".json")).write_text('{"text":"public transcript","cookie":"secret"}', encoding="utf-8")
        db = root / "data" / "pipeline.db"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY,source_group TEXT,video_id TEXT,title TEXT,video_rel_path TEXT,duration_sec REAL,txt_path TEXT,srt_path TEXT,json_path TEXT,asr_status TEXT,asr_finished_at TEXT,private_new_column TEXT)")
            for i, group in enumerate((GROUP, "yt_wujixuanshi", "private_creator"), 1):
                conn.execute("INSERT INTO media_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (i, group, 'BVsample' + str(i), name, name + '.mp4', 60, 'C:\\secret\\' + name + '.txt', name + '.srt', name + '.json', 'done', '2026-01-02', 'password=secret'))
            conn.execute("CREATE TABLE private_new_table (cookie TEXT)")
            conn.execute("INSERT INTO private_new_table VALUES ('secret')")
            conn.commit()
        return root, db, transcripts.parent

    def archive_source(self, name, title):
        db = self.root / name
        with closing(sqlite3.connect(db)) as conn:
            for ddl in archive.BILIYT_DDL:
                conn.execute(ddl)
            conn.execute("INSERT INTO videos(target_id,platform,video_id,title,description,subtitle_text,info_json_relpath,archived_at,updated_at,raw_json) VALUES (?,?,?,?,?,?,?,?,?,?)", (GROUP, 'bilibili', 'BVsample', title, title + ' description', title + ' subtitle', 'video.info.json', '2026-01-01', '2026-01-01', '{"cookie":"secret","title":"public"}'))
            conn.execute("INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,author_name,content,fetched_at) VALUES (?,?,?,?,?,?,?,?)", (GROUP, 'video', 'BVsample', 1, title, 'public author', title + ' comment', '2026-01-01'))
            conn.execute("INSERT INTO search_fts VALUES (?,?,?,?,?,?,?,?)", (GROUP, 'video', 'BVsample', 'stale', 'stale', 'stale', '', ''))
            conn.execute("CREATE TABLE private_unknown (cookie TEXT)")
            conn.commit()
        return db

    def test_structured_json_removes_credentials_recursively(self):
        value = {"text": "public", "nested": [{"cookie": "secret", "server_url": "http://10.0.0.1", "text": "kept"}]}
        self.assertEqual(policy.sanitize_value(value), {"text": "public", "nested": [{"text": "kept"}]})

    def test_all_strings_checked_not_only_path_fields(self):
        for text in ("C:\\private\\name", "http://10.0.0.1/private", "http://localhost:1234", "/home/private/file", "SESSDATA=secret"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                policy.assert_public({"description": text})

    def test_file_allowlist_and_path_validation(self):
        for path in ("movie.mp4", "unknown.exe", "../file.txt", "C:/file.txt", "cookies.txt", ".env.json"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                policy.validate_file_path(path)
        self.assertEqual(policy.validate_file_path("data/public.json"), "data/public.json")

    def test_image_bytes_preserved(self):
        image = self.root / "input.png"
        image.write_bytes(b'\x89PNG\r\n\x1a\noriginal image payload')
        output = self.root / "copy.png"
        policy.sanitize_file(image, output)
        self.assertEqual(output.read_bytes(), image.read_bytes())

    def test_asr_explicit_schema_and_creator_filter(self):
        _, db, transcripts = self.asr_source()
        dest = self.root / "public.db"
        report = policy.export_asr_db(db, dest, transcripts, [GROUP])
        self.assertIn("private_new_column", report["excluded_columns"])
        with closing(sqlite3.connect(dest)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(tables, {"media_items", "pipeline_runs"})
            self.assertEqual(conn.execute("SELECT count(*) FROM media_items").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM pipeline_runs").fetchone()[0], 0)
            row = conn.execute("SELECT video_path,txt_path,audio_path,asr_server_url FROM media_items").fetchone()
            self.assertTrue(row[0].startswith('videos/'))
            self.assertTrue(row[1].startswith('data/transcripts/'))
            self.assertEqual(row[2:], (None, None))

    def test_asr_delta_matches_real_published_v1_column_shape(self):
        # Column names observed in the SHA-verified public 2017.12.14-2026.07.17
        # baseline, kept independent of the implementation's export allowlist.
        legacy_columns = """id source_group video_id title video_rel_path video_path
            audio_path duration_sec txt_path srt_path json_path asr_status
            asr_started_at asr_finished_at asr_server_url created_at updated_at
            audio_status audio_finished_at asr_attempts asr_error asr_message
            asr_mode asr_progress asr_task_id asr_updated_at audio_error
            audio_format audio_preset audio_size_bytes audio_started_at
            video_mtime video_size_bytes""".split()
        _, source, transcripts = self.asr_source()
        with closing(sqlite3.connect(source)) as conn:
            for name in ("asr_error", "asr_message", "asr_task_id", "audio_error"):
                conn.execute(f'ALTER TABLE media_items ADD COLUMN "{name}" TEXT')
                conn.execute(f'UPDATE media_items SET "{name}"=?', ("C:\\private\\diagnostic",))
            conn.commit()
        root = self.root / "restored"
        base = root / "data/db/asr_pipeline.db"
        base.parent.mkdir(parents=True)
        with closing(sqlite3.connect(base)) as conn:
            conn.execute("CREATE TABLE media_items (" + ",".join(f'"{c}" ' + ("INTEGER PRIMARY KEY" if c == "id" else "TEXT") for c in legacy_columns) + ")")
            conn.execute("INSERT INTO media_items(source_group,video_id,title) VALUES (?,?,?)", (GROUP, "BVsample1", "old title"))
            conn.commit()
        update = root / "data/db/deltas/asr_compat.db"
        policy.export_asr_db(source, update, transcripts, [GROUP])
        with closing(sqlite3.connect(update)) as conn:
            self.assertEqual({r[1] for r in conn.execute("PRAGMA table_info(media_items)")}, set(legacy_columns))
        import restore
        restore.merge_delta_sqlite_db(update.relative_to(root).as_posix(), root, "asr")
        with closing(sqlite3.connect(base)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM media_items").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT asr_error,asr_message,asr_task_id,audio_error FROM media_items").fetchone(), (None,) * 4)

    def test_database_complete_output_scan(self):
        path = self.root / "bad.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE videos (description TEXT, raw_json TEXT)")
            conn.execute("INSERT INTO videos VALUES (?,?)", ('C:\\private\\data', '{"cookie":"secret"}'))
            with self.assertRaises(ValueError):
                policy.sanitize_database(conn)

    def test_snapshot_copies_and_sanitizes_fixed_inputs(self):
        db, file = self.sql(), self.text("metadata.json", '{"text":"public","cookie":"secret"}')
        result = snapshots.create_snapshot({"main": db}, {"data/metadata.json": file}, self.root / "snapshot")
        self.assertEqual(json.loads(result.files['data/metadata.json'].read_text()), {"text": "public"})
        file.write_text('{"changed":true}', encoding='utf-8')
        self.assertEqual(json.loads(result.files['data/metadata.json'].read_text()), {"text": "public"})
        self.assertNotIn(str(self.root), json.dumps(result.metadata))
        self.assertEqual(result.metadata['consistency'], 'verified-observation')

    def test_file_race_detected_even_same_size_and_mtime(self):
        file = self.text(text="aaaa")
        original = snapshots.sanitize_file
        def mutate(src, dst):
            original(src, dst)
            old = src.stat()
            src.write_text('bbbb', encoding='utf-8')
            import os
            os.utime(src, ns=(old.st_atime_ns, old.st_mtime_ns))
        with patch.object(snapshots, 'sanitize_file', mutate), self.assertRaisesRegex(RuntimeError, 'File changed'):
            snapshots.create_snapshot({}, {'data/a.txt': file}, self.root / 'race')

    def test_wal_database_race_detected(self):
        db, file = self.sql(), self.text()
        with closing(sqlite3.connect(db)) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            original = snapshots.sanitize_file
            def mutate(src, dst):
                original(src, dst)
                writer.execute("UPDATE test SET content='changed'")
                writer.commit()
            with patch.object(snapshots, 'sanitize_file', mutate), self.assertRaisesRegex(RuntimeError, 'Database changed'):
                snapshots.create_snapshot({'main': db}, {'data/a.txt': file}, self.root / 'race')

    def test_shared_lock_held_during_discovery_backup_and_copy(self):
        state = {'locked': False, 'discoveries': 0}
        file = self.text()
        class Lock:
            def __enter__(self): state['locked'] = True
            def __exit__(self, *args): state['locked'] = False
        def discover():
            self.assertTrue(state['locked'])
            state['discoveries'] += 1
            return {'data/a.txt': file}
        original = snapshots.sanitize_file
        def copy(src, dst):
            self.assertTrue(state['locked'])
            original(src, dst)
        with patch.object(snapshots, 'sanitize_file', copy):
            result = snapshots.create_snapshot({'main': self.sql()}, discover, self.root / 'locked', Lock())
        self.assertFalse(state['locked'])
        self.assertEqual(state['discoveries'], 2)
        self.assertEqual(result.metadata['consistency'], 'shared-lock')

    def test_file_set_changes_detected(self):
        file = self.text()
        calls = []
        def discover():
            calls.append(1)
            return {'data/a.txt': file} if len(calls) == 1 else {}
        with self.assertRaisesRegex(RuntimeError, 'file set changed'):
            snapshots.create_snapshot({}, discover, self.root / 'race')

    def test_archive_database_files_fts_same_priority(self):
        preferred = self.archive_source('archive.db', 'preferred source')
        historical = self.archive_source('history.db', 'historical source')
        biliyt = self.root / 'upstream'
        videos = self.root / 'history'
        primary = biliyt / 'downloads' / 'bilibili' / GROUP
        old = videos / 'bilibili' / GROUP
        primary.mkdir(parents=True)
        old.mkdir(parents=True)
        (primary / 'video.info.json').write_text('{"title":"preferred source"}', encoding='utf-8')
        (old / 'video.info.json').write_text('{"title":"historical source"}', encoding='utf-8')
        (primary / 'unknown.exe').write_bytes(b'not exported')
        files = archive.collect_group_files(GROUP, biliyt, videos)
        self.assertEqual(files['video.info.json'], primary / 'video.info.json')
        self.assertNotIn('unknown.exe', files)
        output = self.root / 'merged.db'
        archive.build_merged_sanitized_db(preferred, historical, output, [GROUP], {GROUP: files})
        with closing(sqlite3.connect(output)) as conn:
            self.assertEqual(conn.execute('SELECT title FROM videos').fetchone()[0], 'preferred source')
            self.assertEqual(conn.execute("SELECT title FROM search_fts WHERE kind='video'").fetchone()[0], 'preferred source')
            self.assertEqual(conn.execute('SELECT count(*) FROM comments').fetchone()[0], 1)
            self.assertEqual(json.loads(conn.execute('SELECT raw_json FROM videos').fetchone()[0]), {'title': 'public'})
            self.assertNotIn('private_unknown', {r[0] for r in conn.execute("SELECT name FROM sqlite_master")})
            self.assertEqual(conn.execute('SELECT count(*) FROM sync_runs').fetchone()[0], 0)

    def test_current_empty_comment_carriers_replace_history(self):
        preferred = self.archive_source('archive.db', 'current source')
        historical = self.archive_source('history.db', 'historical source')
        for path in (preferred, historical):
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("DELETE FROM comments")
                conn.execute("UPDATE videos SET aid='12345'")
                for group in (GROUP, 'private_creator'):
                    conn.execute("INSERT INTO dynamics(target_id,dynamic_id,comment_oid,text_content,archived_at) VALUES (?,?,?,?,?)", (group, 'dynamic-id', 'dynamic-oid', 'public dynamic', '2026-01-01'))
                    conn.execute("INSERT INTO articles(target_id,cv_id,text_content,archived_at) VALUES (?,?,?,?)", (group, 'article-id', 'public article', '2026-01-01'))
                if path == historical:
                    conn.execute("INSERT INTO videos(target_id,platform,video_id,archived_at,updated_at) VALUES (?,?,?,?,?)", (GROUP, 'bilibili', 'history-only', '2026-01-01', '2026-01-01'))
                    for kind, oid in (('video', '12345'), ('dynamic', 'dynamic-oid'), ('article', 'article-id'), ('video', 'history-only')):
                        conn.execute("INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,content,fetched_at) VALUES (?,?,?,?,?,?,?)", (GROUP, kind, oid, 1, oid, 'historicalneedle ' + oid, '2026-01-01'))
                    conn.execute("INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,content,fetched_at) VALUES (?,?,?,?,?,?,?)", ('private_creator', 'dynamic', 'dynamic-oid', 1, 'private', 'private comment', '2026-01-01'))
                conn.commit()
        output = self.root / 'merged.db'
        archive.build_merged_sanitized_db(preferred, historical, output, [GROUP], {})
        with closing(sqlite3.connect(output)) as conn:
            self.assertEqual(conn.execute('SELECT carrier_kind,oid FROM comments').fetchall(), [('video', 'history-only')])
            self.assertEqual(conn.execute("SELECT item_id FROM search_fts WHERE search_fts MATCH 'historicalneedle'").fetchall(), [('video:history-only:history-only',)])
            self.assertEqual(conn.execute("SELECT count(*) FROM dynamics WHERE target_id='private_creator'").fetchone()[0], 0)
        files = {}
        policy.synchronize_comment_files(output, files, self.root / 'rendered')
        for kind, oid in (('video', '12345'), ('dynamic', 'dynamic-oid'), ('article', 'article-id')):
            arc = f'data/archive/bilibili/{GROUP}/comments/{kind}-{oid}.comments.json'
            self.assertEqual(json.loads(files[arc].read_text(encoding='utf-8')), [])
        kept = f'data/archive/bilibili/{GROUP}/comments/video-history-only.comments.json'
        self.assertEqual(json.loads(files[kept].read_text(encoding='utf-8'))[0]['content'], 'historicalneedle history-only')

    def test_current_entities_clear_comments_without_comments_table(self):
        preferred = self.archive_source('archive.db', 'current source')
        historical = self.archive_source('history.db', 'historical source')
        with closing(sqlite3.connect(preferred)) as conn:
            conn.execute('DROP TABLE comments')
            conn.commit()
        output = self.root / 'merged.db'
        archive.build_merged_sanitized_db(preferred, historical, output, [GROUP], {})
        with closing(sqlite3.connect(output)) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM comments').fetchone()[0], 0)

    def test_youtube_baseline_accepts_generated_markdown_and_v1_kind(self):
        import tarfile
        from archive_common import validate_manifest
        group = 'yt_wujixuanshi'
        db = self.archive_source('archive.db', 'public youtube title')
        biliyt, videos = self.root / 'biliyt', self.root / 'videos'
        (biliyt / 'state').mkdir(parents=True)
        import shutil
        shutil.copy2(db, biliyt / 'state/biliyt.db')
        with closing(sqlite3.connect(biliyt / 'state/biliyt.db')) as conn:
            conn.execute("UPDATE videos SET target_id=?,platform='youtube',video_id='abcdefghijk'", (group,))
            conn.execute("UPDATE comments SET target_id=?,oid='abcdefghijk'", (group,))
            conn.commit()
        fake_repo = self.root / 'repo'
        fake_repo.mkdir()
        out = self.root / 'dist'
        with patch.object(archive, 'REPO_ROOT', fake_repo):
            manifest, _ = archive.package_archive('archive-base-2026.01.01-2026.01.01', biliyt, videos, out, [group])
        asset = next(a for a in manifest['assets'] if a['kind'] == 'markdown')
        self.assertEqual(asset['tier'], 'light')
        with tarfile.open(out / asset['name'], 'r:gz') as tar:
            name = f'data/archive/youtube/{group}/comments/video-abcdefghijk.comments.md'
            self.assertIn('public youtube title comment', tar.extractfile(name).read().decode('utf-8'))
        changes = [json.loads(line) for line in (out / 'CHANGES.jsonl').read_text(encoding='utf-8').splitlines()]
        comments = next(r for r in changes if r['entity_type'] == 'comments')
        self.assertTrue(any(path.endswith('.comments.md') for path in comments['files']))
        legacy = dict(manifest, schema_version=1)
        for key in ('db_schema_version', 'changes', 'source_snapshot', 'sequence'):
            legacy.pop(key, None)
        self.assertIs(validate_manifest(legacy), legacy)

    def test_baseline_asr_stages_v2_without_advancing_repo(self):
        source, _, _ = self.asr_source()
        fake_repo = self.root / 'repo'
        fake_repo.mkdir()
        out = self.root / 'dist'
        with patch.object(asr, 'REPO_ROOT', fake_repo):
            manifest, _ = asr.package_asr('asr-base-2026.01.01-2026.01.01', source, out, [GROUP], update_repo_metadata=True)
        self.assertEqual(manifest['schema_version'], 2)
        self.assertTrue((out / 'CHANGES.jsonl').is_file())
        self.assertTrue((out / 'metadata/catalog/items_asr.jsonl').is_file())
        self.assertFalse((fake_repo / 'catalog').exists())
        index = json.loads((out / 'metadata/catalog/releases.json').read_text())
        self.assertEqual(index['streams']['asr']['base']['tag'], manifest['tag'])
        sums = (out / 'SHA256SUMS.txt').read_text()
        self.assertIn('CHANGES.jsonl', sums)
        self.assertEqual(len((out / 'CHANGES.jsonl').read_text().splitlines()), 1)

    def test_public_https_is_not_a_drive_path(self):
        policy.assert_public('https://www.bilibili.com/video/BVsample')
        policy.assert_public('chosenecho/weimingzi_archive')
        policy.assert_public('人生的维度和艺术\\\\宇宙这两个维度\\n后续')
        policy.assert_public('http://caddy监听的域名:caddy监听的端口;')
        with self.assertRaises(ValueError):
            policy.assert_public(r'\\fileserver\share\secret.txt')
        with self.assertRaises(ValueError):
            policy.assert_public('http://intranet:8080/api')

    def test_sanitize_database_handles_escaped_backslashes_in_json(self):
        db = self.root / 'backslash.db'
        with closing(sqlite3.connect(db)) as conn:
            conn.execute('CREATE TABLE videos (id INTEGER PRIMARY KEY, title TEXT, raw_json TEXT)')
            payload = json.dumps({'title': r'草根\学院\遗老派', 'cookie': 'secret'}, ensure_ascii=False)
            conn.execute('INSERT INTO videos(title, raw_json) VALUES (?, ?)', (r'草根\学院\遗老派', payload))
            policy.sanitize_database(conn)
            cleaned = json.loads(conn.execute('SELECT raw_json FROM videos').fetchone()[0])
            self.assertEqual(cleaned, {'title': r'草根\学院\遗老派'})

    def test_interrupted_input_staging_retries_preserving_evidence(self):
        dest = self.root / 'dist' / 'inputs'
        dest.mkdir(parents=True)
        (dest / 'interrupted.txt').write_text('evidence', encoding='utf-8')
        snapshots.create_snapshot({}, {'data/a.txt': self.text()}, dest)
        previous = list(dest.parent.glob('inputs.previous-*'))
        self.assertEqual(len(previous), 1)
        self.assertTrue((previous[0] / 'interrupted.txt').is_file())

    def test_baseline_archive_stages_v2_and_matching_comments(self):
        db = self.archive_source('archive.db', 'current public title')
        biliyt, videos = self.root / 'biliyt', self.root / 'videos'
        (biliyt / 'state').mkdir(parents=True)
        import shutil
        shutil.copy2(db, biliyt / 'state' / 'biliyt.db')
        group = biliyt / 'downloads' / 'bilibili' / GROUP
        group.mkdir(parents=True)
        (group / 'video.info.json').write_text('{"title":"current public title"}', encoding='utf-8')
        fake_repo = self.root / 'repo'
        fake_repo.mkdir()
        out = self.root / 'dist'
        with patch.object(archive, 'REPO_ROOT', fake_repo):
            manifest, _ = archive.package_archive('archive-base-2026.01.01-2026.01.01', biliyt, videos, out, [GROUP])
        self.assertEqual(manifest['schema_version'], 2)
        changes = [json.loads(line) for line in (out / 'CHANGES.jsonl').read_text(encoding='utf-8').splitlines()]
        comments = next(r for r in changes if r['entity_type'] == 'comments')
        self.assertEqual(len(comments['files']), 2)
        cpath = next(path for path in comments['files'] if path.endswith('.json'))
        data = json.loads((out / 'inputs/files' / cpath).read_text(encoding='utf-8'))
        self.assertEqual(data[0]['content'], 'current public title comment')
        self.assertFalse((fake_repo / 'catalog').exists())

    def test_staged_stream_does_not_overwrite_new_other_stream_stats(self):
        source, _, _ = self.asr_source()
        fake_repo = self.root / 'repo'
        fake_repo.mkdir()
        out = self.root / 'dist'
        with patch.object(asr, 'REPO_ROOT', fake_repo):
            manifest, _ = asr.package_asr('asr-base-2026.01.01-2026.01.01', source, out, [GROUP])
        shadow = self.root / 'shadow'
        (shadow / 'catalog').mkdir(parents=True)
        latest = {'latest_tags': {'archive': 'archive-new'}, 'modules': {'archive': {'latest_tag': 'archive-new', 'total_comments': 999}}, 'delta_tags': {'archive': ['archive-delta-new']}}
        (shadow / 'catalog/stats.json').write_text(json.dumps(latest), encoding='utf-8')
        (shadow / 'catalog/releases.json').write_text(json.dumps({'schema_version': 1, 'streams': {}}), encoding='utf-8')
        policy.promote_baseline_metadata(out, shadow, 'asr', manifest)
        result = json.loads((shadow / 'catalog/stats.json').read_text(encoding='utf-8'))
        self.assertEqual(result['modules']['archive'], latest['modules']['archive'])
        self.assertEqual(result['latest_tags']['archive'], 'archive-new')
        self.assertEqual(result['delta_tags']['archive'], ['archive-delta-new'])

    def test_stale_same_stream_baseline_is_rejected(self):
        out, shadow = self.root / 'dist', self.root / 'shadow'
        out.mkdir()
        policy.capture_baseline_context(out, self.root / 'empty-repo', 'asr')
        (shadow / 'catalog').mkdir(parents=True)
        (shadow / 'catalog/releases.json').write_text(json.dumps({'schema_version': 1, 'streams': {'asr': {'base': {'tag': 'new'}, 'deltas': []}}}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'stream changed'):
            policy.promote_baseline_metadata(out, shadow, 'asr', {})

    def test_draft_clean_is_owned_by_publication_state(self):
        manifest = {'schema_version': 2}
        with patch('publish_state.publish_packages') as publish:
            asr.publish_release(self.root / 'asr', 'asr-base-2026.01.01-2026.01.01', 'owner/repo', None, manifest, draft=True, keep_dist=False)
            self.assertTrue(publish.call_args.kwargs['draft'])
            self.assertFalse(publish.call_args.kwargs['keep_dist'])
        with patch('publish_state.publish_packages') as publish:
            archive.publish_release(self.root / 'archive', 'archive-base-2026.01.01-2026.01.01', 'owner/repo', None, manifest, draft=True, keep_dist=False)
            self.assertTrue(publish.call_args.kwargs['draft'])
            self.assertFalse(publish.call_args.kwargs['keep_dist'])

    def test_recovery_runs_before_same_tag_repack(self):
        folder = self.root / '.state/publish'
        folder.mkdir(parents=True)
        (folder / 'transaction.json').write_text(json.dumps({'repo': 'owner/repo', 'phase': 'uploaded', 'packages': [{'tag': 'asr-base-tag'}]}), encoding='utf-8')
        with patch('publish_state.recover_pending', return_value=True) as recover:
            self.assertTrue(policy.recover_before_package(self.root, 'owner/repo', 'asr-base-tag'))
            recover.assert_called_once()


if __name__ == '__main__':
    unittest.main()
