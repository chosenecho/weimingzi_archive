import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import delta
import deliver
import library
import receipt
import storage as fs


class Hub:
    def __init__(self):
        self.row = None
        self.assets_by_name = {}
        self.fail = True
        self.created = 0

    def find(self, tag):
        if tag == delta.BASE:
            return dict(draft=False, prerelease=False)
        return self.row

    def create(self, tag, revision, title, body):
        self.created += 1
        self.row = dict(id=11, tag_name=tag, draft=True, prerelease=False,
                        name=title, body=body, html_url='fixture')
        return self.row

    def upload(self, rid, path):
        if self.fail and self.assets_by_name:
            self.fail = False
            raise OSError('interrupted')
        if path.name in self.assets_by_name:
            raise AssertionError('duplicate upload')
        self.assets_by_name[path.name] = delta.asset(path)
        return self.assets_by_name[path.name]

    def get(self, rid):
        return self.row

    def publish(self, rid, tag):
        self.row['draft'] = False

    def assets(self, rid):
        return list(self.assets_by_name.values())

    def verify(self, actual, expected):
        if actual != expected:
            raise ValueError('mismatch')


class Delta(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        base = Path(t.name)
        self.seed = base/'test.sqlite'
        db = sqlite3.connect(self.seed)
        db.executescript(library.SCHEMA.replace('    PRIMARY KEY(platform,target_id,source_path,sha256),',
            "    asset TEXT NOT NULL DEFAULT '',\n    PRIMARY KEY(platform,target_id,source_path,sha256),").replace(
                'f.storage, f.warning\n', 'f.storage, f.warning, f.asset\n'))
        db.close()
        pinned = patch.object(delta, 'BASE_SHA', fs.digest(self.seed))
        pinned.start()
        self.addCleanup(pinned.stop)
        self.src, self.root = base/'src', base/'store'
        self.out = self.root/'pending/assets'
        self.book = self.src/'bilibili/bili_23191782'
        self.book.mkdir(parents=True)

    def video(self, name='BV001', day='20261227', **extra):
        p = self.book/f'title [{name}].info.json'
        p.write_bytes(delta.encode(dict(id=name,upload_date=day,title='sample',**extra)))
        return p

    def cycle(self, **kw):
        return delta.cycle(self.src,self.root,**kw)

    def test_weekly_archive_includes_seven_days_and_ack_never_packs(self):
        for day in range(1, 8):
            self.video(f'BV{day:010}', f'202701{day:02}')
        tag = self.cycle(seed=self.seed)
        self.assertEqual(tag, 'archive-delta-2027.01.01-2027.01.07')
        self.assertEqual(delta.validate(self.out)['files'], 7)
        self.video('BV0000000008', '20270108')
        self.cycle(confirm=lambda _: True, ack_only=True)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.cycle(), 'archive-delta-2027.01.08-2027.01.08')
        self.assertEqual(delta.validate(self.out)['files'], 1)
        self.cycle(confirm=lambda _: True, ack_only=True)
        self.assertEqual(self.cycle(), 'unchanged')

    def test_weekly_timers_are_the_only_automatic_packers(self):
        deploy = Path(__file__).resolve().parents[2]/'deploy'
        for name in ('wmz-delta', 'wmz-asr-weekly'):
            timer = (deploy/(name+'.timer')).read_text()
            self.assertEqual([x for x in timer.splitlines() if x.startswith('OnCalendar=')],
                             ['OnCalendar=Sun *-*-* 08:30:00 Asia/Shanghai'])
            self.assertIn('Unit='+name+'.service', timer)
        for unit in [deploy/'wmz-collect.service', *(deploy/'wmz-collect.service.d').glob('*.conf')]:
            self.assertNotIn('wmz-delta.service', unit.read_text())

    def test_repacked_history_requires_distinct_paths_and_ordered_updates(self):
        m = dict(files=2)
        rows = [dict(key='same', stored_path='a', action='add'),
                dict(key='same', stored_path='b', action='update')]
        self.assertFalse(delta.valid_entries(m, rows))
        m['ordered_versions'] = True
        self.assertTrue(delta.valid_entries(m, rows))
        self.assertFalse(delta.valid_entries(m, rows[::-1]))
        rows[1]['stored_path'] = 'a'
        self.assertFalse(delta.valid_entries(m, rows))

    def test_replaced_tags_stay_reserved(self):
        self.video()
        self.cycle(seed=self.seed)
        self.cycle(confirm=lambda _: True, ack_only=True)
        state = delta.read(self.root/'state.json')
        old = 'archive-delta-2026.12.28-2026.12.28'
        state['reserved_tags'] = [old]
        delta.save(self.root/'state.json', state)
        self.video('BV002', '20261228')
        self.assertEqual(self.cycle(), old+'-r2')
        self.assertEqual(delta.validate(self.out)['parent'],state['tags'][-1])

    def test_data_dates(self):
        tag, span = delta.dates(['2026-12-30', '', '2026-12-27'], [])
        self.assertEqual(tag, 'archive-delta-2026.12.27-2026.12.30')
        self.assertEqual(span, {'start':'2026-12-27','end':'2026-12-30'})
        with self.assertRaises(ValueError):
            delta.dates([''], [])
        with self.assertRaises(ValueError):
            delta.dates(['2026-02-30'], [])

    def test_production_requires_fresh_collector_delivery(self):
        home = self.src.parent/'collector'
        home.mkdir()
        (home/'state').mkdir()
        self.src = home/'downloads'
        self.book = self.src/'bilibili/bili_23191782'
        self.book.mkdir(parents=True)
        def collect(cmd, check):
            self.video()
            receipt.save(home/'state/last_run.json', dict(mode='sync', run_id='first',
                finished_at='2026-12-30', targets=[dict(platform='bilibili',
                target_id=receipt.TARGET, dry_run=False, failed=0, errors=[])]))
            return type('Run', (), {'returncode':0})()
        with patch.object(receipt, 'HOME', home), patch.object(receipt, 'LIVE', self.root), \
                patch.object(receipt.subprocess, 'run', side_effect=collect) as sync:
            with self.assertRaises(ValueError):
                delta.cycle(self.src.parent, self.root, seed=self.seed)
            receipt.run(home, ['fixture'])
            self.assertEqual(self.cycle(seed=self.seed),'archive-delta-2026.12.27-2026.12.27')
            self.assertEqual(self.cycle(confirm=lambda _:True),'unchanged')
            extra = self.video('BVoutside')
            with self.assertRaises(ValueError):
                self.cycle()
            with self.assertRaises(ValueError):
                receipt.run(home, ['fixture'])
            self.assertEqual(sync.call_count,1)
            extra.unlink()
            self.video(description='injected')
            with self.assertRaises(ValueError):
                self.cycle()
            self.video()
            with self.assertRaises(ValueError):
                receipt.run(home, ['fixture'])  # stale success report
            with self.assertRaises(ValueError):
                self.cycle()
            self.assertFalse(self.out.exists())

    def test_only_successful_biliyt_target_can_confirm(self):
        for override in [dict(platform='youtube'),dict(target_id='foreign'),dict(dry_run=True),
                         dict(failed=1),dict(errors=['failed'])]:
            target=dict(platform='bilibili',target_id=receipt.TARGET,dry_run=False,failed=0,errors=[])
            with self.assertRaises(ValueError):
                receipt.check_report(dict(mode='sync', run_id='new',finished_at='today',
                                          targets=[target | override]),'previous')

    def test_initial_inventory_rejects_preloaded_files_and_links(self):
        self.video()
        with self.assertRaises(ValueError):
            receipt.approved(self.src,self.src.parent)
        home=self.src.parent/'home'
        home.mkdir()
        self.src.rename(home/'downloads')
        with self.assertRaises(ValueError):
            receipt.run(home,['unused'])
        file=next((home/'downloads').rglob('*.json'))
        (home/'shared').hardlink_to(file)
        with self.assertRaises(ValueError):
            receipt.inventory(home)

    def test_no_media_no_empty_release(self):
        for name in ('x.mp4','x.m4a','x.webm','x.mp3','test.part','cookie.txt','config.yaml'):
            (self.book/name).write_bytes(b'data')
        (self.src/'bilibili/other').mkdir()
        (self.src/'bilibili/other/x.md').write_bytes(b'foreign')
        self.assertEqual(self.cycle(seed=self.seed),'unchanged')
        self.assertFalse(self.out.exists())

    def test_one_delivery_keeps_one_parent_across_baseline_date(self):
        self.video('BVolder','20261124')
        self.video('BVnewer','20261230')
        self.assertEqual(self.cycle(seed=self.seed),'archive-delta-2026.11.24-2026.12.30')
        m=delta.validate(self.out)
        self.assertEqual((m['parent'],m['sequence'],m['files']),(delta.BASE,1,2))
        self.assertIn('非音视频资料增量',deliver.description(m,self.out)[0])
        self.assertEqual(self.cycle(confirm=lambda _:True),'unchanged')

    def test_batch_retry_late_arrival_and_revision(self):
        self.video('BVolder','20261124')
        self.assertEqual(self.cycle(seed=self.seed),'archive-delta-2026.11.24-2026.11.24')
        m = delta.validate(self.out)
        self.assertEqual(m['files'],1)
        self.assertIn('非音视频资料增量',deliver.description(m,self.out)[0])
        self.video()
        self.assertEqual(self.cycle(confirm=lambda _:False),'pending')
        self.assertEqual(self.cycle(confirm=lambda _:True),'archive-delta-2026.12.27-2026.12.27')
        self.assertEqual(self.cycle(confirm=lambda _:True),'unchanged')
        self.video(description='new')
        self.assertEqual(self.cycle(),'archive-delta-2026.12.27-2026.12.27-r2')
        self.assertEqual(delta.read(self.out/'MANIFEST.json')['sequence'],3)
        self.assertEqual(self.cycle(confirm=lambda _:True),'unchanged')
        self.video()
        self.assertTrue(self.cycle().endswith('-r3'))
        self.assertEqual(self.cycle(confirm=lambda _:True),'unchanged')
        self.video('BVlate','20180130')
        self.assertEqual(self.cycle(),'archive-delta-2018.01.30-2018.01.30')
        with library.connect(self.out) as db:
            self.assertEqual(len(library.rows(db)),3)
            self.assertEqual(len(library.rows(db,retained=True)),4)

    def test_privacy_and_tamper(self):
        source = self.video(http_headers={'Cookie':'must-not-leak'},formats=[{'url':'https://example.com/private'}])
        self.cycle(seed=self.seed)
        m = delta.validate(self.out)
        names=[line.split()[1] for line in (self.out/'SHA256SUMS.txt').read_text().splitlines()]
        self.assertEqual(names, sorted(names))
        self.assertIn(b'must-not-leak',source.read_bytes())
        with zipfile.ZipFile(self.out/m['packages'][0]['name']) as z:
            self.assertNotIn(b'must-not-leak',z.read(z.namelist()[0]))
        (self.out/'CHANGES.jsonl').write_bytes(b'{}\n')
        with self.assertRaises((ValueError,KeyError)):
            delta.validate(self.out)

    def test_unsafe_and_wrong_author_fail_closed(self):
        path=self.book/'dynamics/test/dynamic.json'
        path.parent.mkdir(parents=True)
        path.write_bytes(delta.encode(dict(id_str='123',modules={'module_author':{'mid':99,'pub_ts':1798570605}})))
        with self.assertRaises(ValueError):
            self.cycle(seed=self.seed)
        self.assertFalse((self.root/'public.tar.gz').exists())
        self.assertEqual(delta.read(self.root/'state.json')['tags'],[delta.BASE])

    def test_release_notes_group_files_and_quote_dynamic(self):
        d=self.book/'dynamics/2026-12-27 - 123'
        d.mkdir(parents=True)
        modules=dict(module_author=dict(mid=23191782,pub_ts=1798344000),
                     module_dynamic=dict(desc=dict(text='第一行 | @someone\n第二行')))
        (d/'dynamic.json').write_bytes(delta.encode(dict(id_str='123',modules=modules)))
        (d/'dynamic.md').write_text('sample',encoding='utf8')
        self.cycle(seed=self.seed)
        _, body=deliver.description(delta.validate(self.out),self.out)
        self.assertIn('新收录 **1 条动态**',body)
        self.assertIn('### 新增作品',body)
        self.assertIn('已有作品无更新',body)
        self.assertNotIn('份',body.split('## 本批概览')[1].split('## 下载与使用')[0])
        self.assertNotIn('文件变化',body)
        self.assertEqual(body.count('https://t.bilibili.com/123'),1)
        self.assertIn(r'第一行 \| ＠someone 第二行',body)
        self.assertNotIn('@someone',body)

    def test_release_notes_distinguish_updates(self):
        self.video()
        self.cycle(seed=self.seed)
        _, body = deliver.description(delta.validate(self.out), self.out)
        self.assertIn("新收录 **1 个视频**", body)
        self.assertIn("BV001", body)
        self.assertIn("## 变更记录", body)
        self.cycle(confirm=lambda _:True)
        self.video(description="changed")
        self.cycle()
        _, body = deliver.description(delta.validate(self.out), self.out)
        self.assertNotIn("新收录", body)
        self.assertIn("### 已有作品更新", body)
        self.assertIn("更新作品信息", body)
        self.assertNotIn("### 新增作品", body)
        self.assertIn("上一批", body)

    def test_changelog_mixed_works_and_formats(self):
        self.video()
        comments = self.book/'title [BV001].comments.json'
        comments.write_bytes(delta.encode(dict(text='before')))
        comments.with_suffix('.md').write_bytes(b'before')
        self.cycle(seed=self.seed)
        self.cycle(confirm=lambda _:True)
        comments.write_bytes(delta.encode(dict(text='after')))
        comments.with_suffix('.md').write_bytes(b'after')
        (self.book/'title [BV001].zh.srt').write_bytes(b'1\n00:00:00,000 --> 00:00:01,000\ntest')
        self.video('BV002')
        self.cycle()
        _, body = deliver.description(delta.validate(self.out),self.out)
        added, updated = body.split('### 已有作品更新')
        self.assertIn('BV002',added)
        self.assertNotIn('BV001',added)
        self.assertEqual(updated.count('BV001'),1)
        self.assertEqual(updated.count('评论快照'),1)
        self.assertIn('补充中文字幕；更新评论快照',updated)

    @patch("deliver.subprocess.check_output", return_value=b"")
    def test_network_retry(self, _remote):
        self.video()
        self.cycle(seed=self.seed)
        hub=Hub()
        with self.assertRaises(OSError):
            deliver.publish(self.out,'fixture',hub)
        self.assertTrue(hub.row['draft'])
        deliver.publish(self.out,'fixture',hub)
        deliver.publish(self.out,'fixture',hub)
        self.assertEqual(hub.created,1)
        self.assertFalse(hub.row['draft'])
        self.assertEqual(len(hub.assets_by_name),5)
        self.assertNotIn('全量',hub.row['name'])

    def test_covered_comment_bundles_are_matched_by_thread_only_on_import(self):
        index=self.seed.parent/'threads.json'
        index.write_bytes(delta.encode({'1-123':'BVold'}))
        comment=self.book/'comments/1-123.json'
        comment.parent.mkdir()
        comment.write_bytes(delta.encode(dict(type=1,oid=123,fetched_at='2026-12-26T02:00:00Z')))
        comment.with_suffix('.md').write_bytes(b'existing')
        with self.assertRaises(ValueError):
            self.cycle(seed=self.seed,thread_index=index)
        with patch.object(delta,'THREAD_SHA',fs.digest(index)):
            self.assertEqual(self.cycle(seed=self.seed,thread_index=index),'unchanged')
        comment.write_bytes(delta.encode(dict(type=1,oid=123,fetched_at='2026-12-26T17:30:00Z')))
        self.assertEqual(self.cycle(),'archive-delta-2026.12.27-2026.12.27')
        self.assertEqual(delta.validate(self.out)['files'],1)

    def test_profile_timestamp_does_not_extend_work_dates(self):
        self.video('BVone', '20261228')
        self.video('BVtwo', '20261229')
        profile=self.book/'profile/profile.json'
        profile.parent.mkdir()
        profile.write_bytes(delta.encode(dict(uid=23191782,fetched_at='2026-12-30T01:00:00Z')))
        self.assertEqual(self.cycle(seed=self.seed),'archive-delta-2026.12.28-2026.12.29')
        self.assertEqual(delta.validate(self.out)['files'],3)
        self.assertEqual(self.cycle(confirm=lambda _:True),'unchanged')

    def test_profile_change_waits_for_content_and_registries_stay_with_images(self):
        profile=self.book/'profile/profile.json'
        profile.parent.mkdir()
        profile.write_bytes(delta.encode(dict(uid=23191782,fetched_at='2026-12-27T01:00:00Z')))
        registry=self.book/'card_images/links.json'
        registry.parent.mkdir()
        registry.write_bytes(b'{}')
        self.video()
        self.assertEqual(self.cycle(seed=self.seed),'archive-delta-2026.12.27-2026.12.27')
        self.assertEqual(delta.validate(self.out)['by_role'],{'profile':1,'metadata':1,'registry':1})
        profile.write_bytes(delta.encode(dict(uid=23191782,fetched_at='2026-12-28T01:00:00Z')))
        self.assertEqual(self.cycle(confirm=lambda _:True),'unchanged')
        self.assertFalse(self.out.exists())
        self.video('BVlater','20261229')
        self.cycle()
        self.assertEqual(delta.validate(self.out)['by_role'],{'metadata':1,'profile':1})
