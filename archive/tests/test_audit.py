from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import audit
import delta
import library
import receipt
import storage as fs


class Audit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.live = self.home/'live'
        self.source = self.home/'downloads'
        self.seed = self.home/'baseline.sqlite'
        self.book = self.source/'bilibili/bili_23191782'
        self.book.mkdir(parents=True)
        (self.home/'state').mkdir()
        (self.home/'.state').mkdir()
        with sqlite3.connect(self.seed) as db:
            db.executescript(library.SCHEMA.replace('    PRIMARY KEY(platform,target_id,source_path,sha256),',
                "    asset TEXT NOT NULL DEFAULT '',\n    PRIMARY KEY(platform,target_id,source_path,sha256),").replace(
                    'f.storage, f.warning\n', 'f.storage, f.warning, f.asset\n'))
        db.close()
        index = self.home/'.state/threads.json'
        index.write_bytes(b'{}')
        self.pin(delta,'BASE_SHA',fs.digest(self.seed))
        self.pin(delta,'THREAD_SHA',fs.digest(index))
        self.pin(audit,'BASE_ASSETS',hashlib.sha256(b'{}').hexdigest())
        self.releases = {delta.BASE:dict(draft=False,prerelease=False,assets=[])}
        self.pin(audit,'remote_releases',lambda tags:{t:self.releases[t] for t in tags if t in self.releases})
        receipt.save(self.home/'state/last_run.json', dict(mode='sync',run_id='new',
            finished_at=datetime.now(timezone.utc).isoformat(),targets=[dict(
                target_id=receipt.TARGET,platform='bilibili',dry_run=False,failed=0,errors=[])]))
        self.add_video('BVone')
        self.tag = delta.cycle(self.source,self.live,seed=self.seed)
        self.confirm()

    def pin(self, obj, name, value):
        override = patch.object(obj, name, value)
        override.start()
        self.addCleanup(override.stop)

    def add_video(self, name):
        (self.book/f'[{name}].info.json').write_bytes(delta.encode(dict(id=name,upload_date='20261229')))
        receipt.save(self.home/'delivery.json',dict(run_id='new',files=receipt.fingerprints(self.home)))

    def confirm(self):
        folder = self.live/'pending/assets'
        tag = delta.read(folder/'MANIFEST.json')['tag']
        self.releases[tag] = dict(draft=False, prerelease=False, assets=[
            dict(name=p.name,size=p.stat().st_size,state='uploaded',digest='sha256:'+fs.digest(p))
            for p in folder.iterdir()])
        delta.cycle(self.source,self.live,confirm=lambda _:True,ack_only=True)

    def verify(self, full=True):
        report = {}
        audit.audit(self.home,self.live,full,report)
        return report

    def test_local_and_remote_are_read_only(self):
        before = {p:fs.digest(p) for p in self.home.rglob('*') if p.is_file()}
        self.assertEqual(self.verify(False)['files'],1)
        self.assertEqual(self.verify()['last_delta'],self.tag)
        self.assertEqual(before,{p:fs.digest(p) for p in self.home.rglob('*') if p.is_file()})

    def test_daily_rejects_changed_delivery(self):
        next(self.book.iterdir()).write_bytes(b'{}')
        with self.assertRaisesRegex(audit.Fault,'交付文件'):
            self.verify(False)

    def failed_report(self):
        with patch.object(receipt, 'HOME', self.home), patch.object(receipt, 'LIVE', self.live), \
                patch.object(audit, 'REPORTS', self.home), patch('builtins.print') as output:
            self.assertEqual(audit.main(False), 1)
        report = delta.read(self.home/'daily.json')
        self.assertEqual(report, delta.read(self.home/'latest.json'))
        self.assertNotIn('PRIVATE', str(report))
        self.assertNotIn('PRIVATE', output.call_args.args[0])
        return report['errors'][0]

    def test_incomplete_and_readonly_are_distinguished(self):
        (self.home/'.incomplete').touch()
        self.assertEqual(self.failed_report(), '采集交付：采集未完成，交付尚未确认')
        path = self.home/'state/last_run.json'
        last = delta.read(path)
        last['targets'][0].update(failed=1, errors=['[Errno 30] /PRIVATE/auth/bilibili.txt'])
        receipt.save(path, last)
        self.assertIn('认证文件只读', self.failed_report())
        (self.home/'.incomplete').unlink()
        self.assertIn('采集报告未通过', self.failed_report())

    def test_bad_json_and_unexpected_errors_are_redacted(self):
        (self.live/'state.json').write_text('PRIVATE')
        self.assertEqual(self.failed_report(), '发布状态与目录摘要：JSON 格式错误')
        with patch.object(receipt, 'approved', side_effect=RuntimeError('PRIVATE')):
            self.assertEqual(self.failed_report(), '采集交付：未分类异常')

    def test_weekly_checks_earlier_release(self):
        self.add_video('BVtwo')
        delta.cycle(self.source,self.live)
        self.confirm()
        self.assertEqual(self.verify()['files'],2)
        self.releases[self.tag]['assets'].pop()
        self.assertEqual(self.verify(False)['files'],2)
        with self.assertRaisesRegex(audit.Fault,'GitHub'):
            self.verify()

    def test_parent_mismatch_and_missing_remote(self):
        manifest = self.live/('done-'+self.tag)/'assets/MANIFEST.json'
        delta.save(manifest,dict(delta.read(manifest),parent='other'))
        with self.assertRaisesRegex(audit.Fault,'发布链'):
            self.verify()
        del self.releases[self.tag]
        with self.assertRaisesRegex(audit.Fault,'缺少'):
            self.verify(False)

    def test_pending_is_valid_but_corrupt_transport_is_not(self):
        self.add_video('BVtwo')
        next_tag = delta.cycle(self.source,self.live)
        self.assertEqual(self.verify()['pending'],[next_tag])
        (self.live/'public.tar.gz').unlink()
        with self.assertRaisesRegex(audit.Fault,'传输包'):
            self.verify(False)

    def test_incorrect_directory_digest_fails(self):
        marker = self.live/'state.json'
        delta.save(marker,dict(delta.read(marker),catalog='0'*64))
        with self.assertRaisesRegex(audit.Fault,'目录摘要'):
            self.verify(False)
