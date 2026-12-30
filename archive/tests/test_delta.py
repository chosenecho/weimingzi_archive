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

    def test_data_dates(self):
        tag, span = delta.dates(['2026-12-30', '', '2026-12-27'], [])
        self.assertEqual(tag, 'archive-delta-2026.12.27-2026.12.30')
        self.assertEqual(span, {'start':'2026-12-27','end':'2026-12-30'})
        with self.assertRaises(ValueError):
            delta.dates([''], [])
        with self.assertRaises(ValueError):
            delta.dates(['2026-02-30'], [])

    def test_no_media_no_empty_release(self):
        for name in ('x.mp4','x.m4a','x.webm','x.mp3','test.part','cookie.txt','config.yaml'):
            (self.book/name).write_bytes(b'data')
        (self.src/'bilibili/other').mkdir()
        (self.src/'bilibili/other/x.md').write_bytes(b'foreign')
        self.assertEqual(self.cycle(seed=self.seed),'unchanged')
        self.assertFalse(self.out.exists())

    def test_batch_retry_late_arrival_and_revision(self):
        self.video('BVolder','20261124')
        self.video()
        self.assertEqual(self.cycle(seed=self.seed,backfill=True),'archive-delta-2026.11.24-2026.11.24')
        m = delta.validate(self.out)
        self.assertEqual(m['files'],1)
        self.assertIn('历史补件',deliver.description(m)[0])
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

    def test_network_retry(self):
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
