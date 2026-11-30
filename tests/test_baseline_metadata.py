"""Baseline summaries use immutable package evidence, never the current union."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_metadata as metadata
from publish_state import _metadata_files


class BaselineMetadataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.prefix = b'prefix\r\n\xef\xbb\xbf keep bytes\r\n'
        self.suffix = b'\r\nsuffix\r\n'
        (self.root / 'README.md').write_bytes(self.prefix + metadata.README_TABLE_START.encode() + b'\r\nold\r\n' + metadata.README_TABLE_END.encode() + self.suffix)

    def manifest(self, stream):
        tag = stream + '-base-2026.01.02-2026.03.04'
        manifest = dict(tag=tag, modules=[stream], date_range={'start': '2026-01-02', 'end': '2026-03-04'}, total_archive_bytes=2048, assets=[{'files': 7}, {'files': 2}])
        path = self.root / 'manifests' / tag / 'MANIFEST.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(manifest), encoding='utf-8')
        return manifest

    def promote(self, stream, module):
        manifest = self.manifest(stream)
        out = self.root / ('out-' + stream)
        staged = out / 'metadata/catalog'
        staged.mkdir(parents=True, exist_ok=True)
        (out / 'PACKAGE_CONTEXT.json').write_text(json.dumps({'expected_stream': None}), encoding='utf-8')
        prepared = {'modules': {stream: dict(module, latest_tag=manifest['tag'])}, 'updated_at_utc': '2026-04-01T00:00:00Z'}
        (staged / 'stats.json').write_text(json.dumps(prepared), encoding='utf-8')
        with patch('archive_common.update_release_index'):
            metadata.promote_baseline_metadata(out, self.root, stream, manifest)
        return manifest['tag']

    def readme(self):
        return (self.root / 'README.md').read_text(encoding='utf-8')

    def test_three_stream_baselines_and_other_state_are_preserved(self):
        modules = {
            'asr': {'total_db_records': 12, 'total_txt_files': 11, 'total_srt_files': 11, 'total_json_files': 10, 'total_duration_hours': 3.25, 'groups': {'bili_23191782': {'shared_output_paths': ['shared.txt']}}},
            'archive': {'total_videos': 21, 'total_dynamics': 22, 'total_articles': 23, 'total_comments': 24},
            'polished': {'total_db_records': 32, 'total_md_files': 31, 'total_output_chars': 1234},
        }
        other = {'latest_tag': 'future-base', 'extra': [1, 2]}
        catalog = self.root / 'catalog'
        catalog.mkdir()
        (catalog / 'stats.json').write_text(json.dumps({'modules': {'future': other}, 'latest_tags': {'future': 'future-base'}, 'delta_tags': {'future': ['future-delta']}}), encoding='utf-8')
        tags = {stream: self.promote(stream, mod) for stream, mod in modules.items()}
        stats = json.loads((catalog / 'stats.json').read_text(encoding='utf-8'))
        self.assertEqual(stats['modules']['future'], other)
        self.assertEqual(stats['delta_tags']['future'], ['future-delta'])
        for stream, mod in modules.items():
            self.assertEqual(stats['modules'][stream], dict(mod, latest_tag=tags[stream], delta_tags=[]))
        for stream, tag in tags.items():
            snapshot = json.loads((catalog / 'baselines' / (tag + '.json')).read_text(encoding='utf-8'))
            self.assertEqual(snapshot['statistics']['latest_tag'], tag)
            self.assertEqual(snapshot['statistics']['total_db_records'] if stream != 'archive' else snapshot['statistics']['total_videos'], modules[stream].get('total_db_records', 21))
            self.assertIn('catalog/baselines/' + tag + '.json', _metadata_files(self.root))
        self.assertEqual(json.loads((catalog / 'baselines' / (tags['asr'] + '.json')).read_text())['statistics']['groups'], modules['asr']['groups'])
        rendered = self.readme()
        self.assertIn('12 条记录', rendered)
        self.assertIn('11 份 `.txt`', rendered)
        self.assertIn('3.25h', rendered)
        self.assertIn('21 条视频', rendered)
        self.assertIn('31 份 Markdown', rendered)
        self.assertIn('2026-01-02 ~ 2026-03-04', rendered)
        self.assertIn('2.00 KiB', rendered)
        self.assertIn('2 个分包', rendered)
        self.assertIn('9 个文件', rendered)
        raw = (self.root / 'README.md').read_bytes()
        self.assertTrue(raw.startswith(self.prefix))
        self.assertTrue(raw.endswith(self.suffix))
        metadata.update_readme_snapshot_section(self.root, stats)
        self.assertEqual(raw, (self.root / 'README.md').read_bytes())

    def test_incremental_union_does_not_change_any_baseline(self):
        for stream, module in [('asr', {'total_db_records': 12, 'total_duration_hours': 3.25}), ('archive', {'total_videos': 21}), ('polished', {'total_md_files': 31, 'total_output_chars': 1234})]:
            self.promote(stream, module)
        before = self.readme()
        stats = json.loads((self.root / 'catalog/stats.json').read_text())
        for stream, mod in stats['modules'].items():
            mod.update(total_db_records=999, total_duration_hours=99, total_videos=888, total_md_files=777, total_output_chars=5555, delta_tags=[stream + '-delta'])
        snapshots = {p: p.read_bytes() for p in (self.root / 'catalog/baselines').glob('*.json')}
        metadata.update_readme_snapshot_section(self.root, stats)
        after = self.readme()
        self.assertEqual([line for line in before.splitlines() if '| 基线 ' in line], [line for line in after.splitlines() if '| 基线 ' in line])
        self.assertIn('999 条记录', after)
        self.assertIn('777 份 Markdown', after)
        for path, data in snapshots.items():
            self.assertEqual(data, path.read_bytes())

    def test_manifest_dates_take_priority_and_staged_history_cannot_replace_other_stream(self):
        tag = self.promote('asr', {'total_db_records': 0, 'content_date_min': '1999-01-01', 'content_date_max': '1999-12-31'})
        baseline_path = self.root / 'catalog/baselines' / (tag + '.json')
        original = baseline_path.read_bytes()
        # A later package may carry historical copies; the shadow's evidence wins.
        staged = self.root / 'out-archive/metadata/catalog/baselines'
        staged.mkdir(parents=True)
        (staged / (tag + '.json')).write_text('{}', encoding='utf-8')
        self.promote('archive', {'total_videos': 1})
        self.assertEqual(baseline_path.read_bytes(), original)
        line = next(line for line in self.readme().splitlines() if '| 基线 ' in line and '`asr`' in line)
        self.assertIn('0 条记录', line)
        self.assertIn('2026-01-02 ~ 2026-03-04', line)
        self.assertNotIn('1999-', line)

    def _link_fixture(self, location, real):
        case = self.root / ('link-' + location + ('-real' if real else '-mock'))
        out, shadow, outside = case / 'out', case / 'shadow', case / 'outside'
        out.mkdir(parents=True)
        outside.mkdir()
        context = out / 'PACKAGE_CONTEXT.json'
        if location != 'context':
            context.write_text('{"expected_stream": null}', encoding='utf-8')
        staged = out / 'metadata'
        if location != 'metadata':
            (staged / 'catalog').mkdir(parents=True)
            (staged / 'catalog/allowed.csv').write_text('ordinary metadata', encoding='utf-8')
        links = {'context': context, 'manifest': out / 'MANIFEST.json',
                 'stats': staged / 'catalog/stats.json', 'file': staged / 'catalog/external.csv',
                 'directory': staged / 'catalog/external', 'metadata': staged}
        link = links[location]
        is_dir = location in ('directory', 'metadata')
        target = outside / ('directory' if is_dir else 'external.json')
        if is_dir:
            target.mkdir()
            (target / 'secret.csv').write_text('outside bytes', encoding='utf-8')
        else:
            target.write_text('outside bytes', encoding='utf-8')
        if real:
            try:
                link.symlink_to(target, target_is_directory=is_dir)
            except (OSError, NotImplementedError) as error:
                self.skipTest('Native symlink creation unavailable: ' + str(error))
        else:
            # This fallback exercises preflight ordering when Windows denies symlink creation.
            if is_dir:
                link.mkdir()
            else:
                link.write_text('outside bytes', encoding='utf-8')
        return out, shadow, target, link

    def test_promotion_rejects_native_source_links_before_shadow_writes(self):
        for location in ('context', 'manifest', 'stats', 'file', 'directory', 'metadata'):
            with self.subTest(location=location):
                out, shadow, target, link = self._link_fixture(location, real=True)
                with patch('archive_common.update_release_index') as update_index:
                    with self.assertRaisesRegex(ValueError, 'symbolic links'):
                        metadata.promote_baseline_metadata(out, shadow, 'asr', {'tag': 'asr-base'})
                    update_index.assert_not_called()
                self.assertFalse(shadow.exists())
                self.assertTrue(target.exists())

    def test_promotion_link_preflight_mock_fallback_precedes_copy_and_stats_read(self):
        original = Path.is_symlink
        for location in ('context', 'manifest', 'stats', 'file', 'directory', 'metadata'):
            with self.subTest(location=location):
                out, shadow, target, link = self._link_fixture(location, real=False)
                with patch.object(Path, 'is_symlink', lambda path: path == link or original(path)):
                    with patch('archive_common.update_release_index') as update_index:
                        with self.assertRaisesRegex(ValueError, 'symbolic links'):
                            metadata.promote_baseline_metadata(out, shadow, 'asr', {'tag': 'asr-base'})
                        update_index.assert_not_called()
                self.assertFalse(shadow.exists())
                content = target / 'secret.csv' if target.is_dir() else target
                self.assertEqual(content.read_text(encoding='utf-8'), 'outside bytes')

    def test_old_manifest_has_verifiable_facts_without_guessed_statistics(self):
        modules = {}
        for stream in ('asr', 'archive', 'polished'):
            manifest = self.manifest(stream)
            modules[stream] = {'latest_tag': manifest['tag'], 'total_db_records': 987654, 'total_videos': 987654, 'total_md_files': 987654, 'total_duration_hours': 987654}
        metadata.update_readme_snapshot_section(self.root, {'modules': modules})
        lines = [line for line in self.readme().splitlines() if '| 基线 ' in line]
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertIn('未记录', line)
            self.assertIn('2026-01-02 ~ 2026-03-04', line)
            self.assertNotIn('987654', line)
            self.assertNotIn('987,654', line)
        self.assertNotIn('1,980', self.readme())
        self.assertIn('catalog/polished_bili_23191782.csv', self.readme())


if __name__ == '__main__':
    unittest.main()
