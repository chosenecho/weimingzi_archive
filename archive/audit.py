"""Read-only audits of the production collector and the accepted public chain."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sys
import sqlite3
from contextlib import closing
import tarfile
import time
from urllib.request import Request, urlopen
from urllib.error import URLError

import delta
import filing
import library
import receipt
import storage as fs

REPORTS = Path('/var/lib/wmz-audit')
# SHA-256 of the sorted public baseline asset map {name: [size, "sha256:..."]}.
BASE_ASSETS = '2a14f3cdb76e937f0f6d531687a639567dda2c043dbd68a02f26c30381036012'
TAG = re.compile(r'archive-delta-\d{4}\.\d\d\.\d\d-\d{4}\.\d\d\.\d\d(?:-r[0-9]+)?')


class Fault(Exception):
    """Only fixed, non-sensitive diagnostics may appear in the health report."""


def check(ok, message):
    if not ok:
        raise Fault(message)


def collector(home, report):
    if (home/'.incomplete').exists():
        reason = '采集未完成，交付尚未确认'
        try:
            targets = delta.read(home/'state/last_run.json')['targets']
            if any('[Errno 30]' in error and 'auth/bilibili.txt' in error
                   for target in targets for error in target['errors'] if isinstance(error, str)):
                reason += '，最近报告显示认证文件只读'
        except (OSError, ValueError, TypeError, KeyError):
            pass
        raise Fault(reason)
    proof = receipt.approved(home/'downloads', home)
    report['stage'] = '采集报告'
    last = delta.read(home/'state/last_run.json')
    try:
        receipt.check_report(last, None)
    except ValueError:
        raise Fault('采集报告未通过，检查目标、同步模式和失败项') from None
    check(proof['run_id'] == last['run_id'], '交付清单与采集报告不匹配')
    report['stage'] = '采集完成时间'
    finished = datetime.fromisoformat(last['finished_at'].replace('Z', '+00:00'))
    check(finished.tzinfo and -300 <= time.time()-finished.timestamp() <= 9000, '最近成功采集时间异常')
    report['stage'] = '交付文件与基线摘要'
    check(receipt.fingerprints(home) == proof['files'], '交付文件摘要不匹配')
    check(fs.digest(home/'baseline.sqlite') == delta.BASE_SHA and
          fs.digest(home/'.state/threads.json') == delta.THREAD_SHA, '公开基线或评论区索引不匹配')
    report.update(delivered=len(proof['files']), collected=int(finished.timestamp()))
    return proof


def remote_releases(tags):
    """Page through public metadata only. Unrelated releases never enter the chain."""
    rows = {}
    for page in range(1, 1001):
        url = f'https://api.github.com/repos/{delta.REPO}/releases?per_page=100&page={page}'
        for attempt in range(3):
            try:
                with urlopen(Request(url, headers={'User-Agent':'wmz-audit'}), timeout=30) as stream:
                    batch = json.load(stream)
                break
            except (URLError, TimeoutError, OSError, ValueError):
                if attempt == 2:
                    raise Fault('GitHub 公开附件元数据读取失败') from None
                time.sleep(2**attempt)
        for row in batch:
            tag = row['tag_name']
            if tag in tags:
                check(tag not in rows, '远端发布标签重复')
                rows[tag] = row
        if len(batch) < 100 or tags <= rows.keys():
            break
    return rows


def remote_assets(row):
    check(not row['draft'] and not row['prerelease'], '发布状态异常')
    assets = {}
    for a in row['assets']:
        check(a['state'] == 'uploaded' and a['name'] not in assets and
              re.fullmatch('sha256:[0-9a-f]{64}', a.get('digest') or ''), '远端附件状态或摘要异常')
        assets[a['name']] = [a['size'], a['digest']]
    return assets


def baseline_assets(assets):
    canonical = json.dumps(assets, sort_keys=True, separators=(',', ':')).encode()
    check(hashlib.sha256(canonical).hexdigest() == BASE_ASSETS, '公开基线附件集合、大小或摘要不符')


def verify_batch(folder, tag, parent, sequence, remote):
    m = delta.read(folder/'MANIFEST.json')
    check(m['tag'] == tag and m['base'] == delta.BASE and m['parent'] == parent and
          m['sequence'] == sequence and m['targets'] == filing.TARGETS and
          m['scope'] == delta.POLICY, '增量清单与发布链不匹配')
    specs = [m['catalog'], m['changes'], *m['packages']]
    check(m['changes'] == delta.asset(folder/'CHANGES.jsonl') and m['catalog']['name']=='catalog.sqlite'
          and [p['name'] for p in m['packages']] ==
          [f'{tag}-{i:03}.zip' for i in range(1, len(m['packages'])+1)], '增量分包或变更清单异常')
    assets = {a['name']:[a['size'], 'sha256:'+a['sha256']] for a in specs}
    for name in ('MANIFEST.json','SHA256SUMS.txt'):
        p = folder/name
        assets[name] = [p.stat().st_size, 'sha256:'+fs.digest(p)]
    sums = ''.join(f'{item[1][7:]}  {name}\n' for name, item in sorted(assets.items())
                   if name != 'SHA256SUMS.txt')
    check(sums.encode() == (folder/'SHA256SUMS.txt').read_bytes(), '本地附件校验表不一致')
    check(assets == remote, 'GitHub 增量附件集合、大小或摘要不符')
    changes = [json.loads(line) for line in (folder/'CHANGES.jsonl').read_bytes().splitlines()]
    check(delta.valid_entries(m, changes) and
          sum(x['size'] for x in changes) == m['bytes'], '增量文件计数或字节数异常')
    stem, span = delta.batch_dates(changes, [])
    check(span == m['date_range'] and tag.split('-r')[0] == stem, '增量日期与资料不符')
    return m, changes


def holdings(db):
    return {path:(f'{platform}/{target}/{rel}', sha, size, asset, role)
            for platform,target,rel,path,sha,size,asset,role in db.execute(
                'SELECT platform,target_id,source_path,stored_path,sha256,size,asset,role FROM files')}


def current(db):
    return {f'{p}/{t}/{rel}':path for p,t,rel,path in db.execute(
        'SELECT platform,target_id,source_path,stored_path FROM files WHERE current=1')}


def replay(expected, active, changes, manifest):
    packages = {pkg['name'] for pkg in manifest['packages']}
    for row in changes:
        key, path = row['key'],row['stored_path']
        check(row['asset'] in packages and row['action'] == ('update' if key in active else 'add'),
              '增量条目归属或动作不符')
        item = (key,row['sha256'],row['size'],row['asset'],row['role'])
        check(path not in expected or item[:3] == expected[path][:3], '历史文件路径被覆盖')
        expected[path] = item
        active[key] = path


def transfer(live, state, report):
    pending = live/'pending'
    public = live/'public.tar.gz'
    check(pending.is_dir() == public.is_file(), '待发布批次与传输包不匹配')
    if not pending.is_dir():
        return
    folder = pending/'assets'
    m = delta.validate(folder)
    nxt = delta.read(pending/'next.json')
    check(m['parent'] == state['tags'][-1] and m['sequence'] == len(state['tags']) and
          nxt['tags'] == state['tags']+[m['tag']] and nxt['catalog'] == m['catalog']['sha256'],
          '待发批次未接续当前目录')
    wanted = {p.name:delta.asset(p) for p in folder.iterdir()}
    with tarfile.open(public,'r|gz') as bundle:
        for member in bundle:
            check(member.isreg() and member.name in wanted, '传输包出现异常成员')
            item = wanted.pop(member.name)
            check(member.size == item['size'], '传输成员长度异常')
            digest = hashlib.sha256()
            with bundle.extractfile(member) as stream:
                for chunk in iter(lambda: stream.read(1024**2), b''):
                    digest.update(chunk)
            check(digest.hexdigest() == item['sha256'], '传输成员摘要不符')
    check(not wanted, '传输包缺件')
    report['pending'].append(m['tag'])


def audit(home, live, full, report):
    report['stage'] = '采集交付'
    proof = collector(home, report)
    report['stage'] = '发布状态与目录摘要'
    state = delta.read(live/'state.json')
    tags = state['tags']
    check(tags and tags[0] == delta.BASE and len(tags) == len(set(tags)) and
          all(TAG.fullmatch(tag) for tag in tags[1:]), '发布标签或基线不符')
    check(fs.digest(live/'catalog.sqlite') == state['catalog'], '累计目录摘要不符')
    check({p.name for p in live.glob('done-*')} == {'done-'+tag for tag in tags[1:]},
          '已确认的增量回执与标签不符')
    report.update(last_delta=tags[-1], batches=len(tags), pending=[],
                  changes_since_publish=sum(state['seen'].get(k)!=v for k,v in proof['files'].items()))
    report['stage'] = '待发包'
    transfer(live, state, report)
    report['stage'] = 'GitHub 附件'
    selected = set(tags) if full else {tags[-1]}
    rows = remote_releases(selected)
    check(selected == rows.keys(), 'GitHub 缺少已确认的发布')
    remote = {tag:remote_assets(row) for tag,row in rows.items()}
    report['remote_assets'] = sum(map(len,remote.values()))
    if delta.BASE in remote:
        baseline_assets(remote[delta.BASE])
    report['stage'] = '基线与增量清单'
    if full:
        with closing(sqlite3.connect((home/'baseline.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
            expected, active = holdings(db), current(db)
    last_sha = delta.BASE_SHA
    for i, tag in enumerate(tags[1:], 1):
        if tag not in selected:
            continue
        m, changes = verify_batch(live/('done-'+tag)/'assets',tag,tags[i-1],i,remote[tag])
        last_sha = m['catalog']['sha256']
        if full:
            replay(expected, active, changes, m)
    check(last_sha == state['catalog'], '公开目录与本地进度不匹配')
    report['stage'] = '累计目录校验'
    with library.connect(live) as db:
        pragma = 'PRAGMA integrity_check' if full else 'PRAGMA quick_check'
        check(db.execute(pragma).fetchone()[0]=='ok' and not db.execute('PRAGMA foreign_key_check').fetchone(),
              '累计 SQLite 完整性检查失败')
        check(not db.execute("""SELECT 1 FROM files WHERE source_stamp<>'' OR stored_stamp<>'' OR
              storage<>'copy' OR warning<>'' OR role IN ('audio','video','music') LIMIT 1""").fetchone(),
              '目录存在私有记录或音视频')
        report['files'] = db.execute('SELECT count(*) FROM inventory').fetchone()[0]
        report['retained'] = db.execute('SELECT count(*) FROM files WHERE current=0').fetchone()[0]
        for kind in ('video','article','dynamic'):
            report[kind] = db.execute("SELECT count(*) FROM works WHERE platform='bilibili' AND kind=?",
                                      (kind,)).fetchone()[0]
        if full:
            check(expected == holdings(db) and active == current(db), '逐件重放与累计目录不一致')
    report['stage'] = '审计结束复核'
    check(not (home/'.incomplete').exists() and delta.read(home/'delivery.json') == proof
          and delta.read(live/'state.json') == state, '审计期间交付或发布状态变化，需重试')
    report.pop('stage')


def diagnostic(exc):
    """Never interpolate paths, upstream errors, payloads or exception messages."""
    if isinstance(exc, Fault):
        return str(exc)
    for kind, reason in ((FileNotFoundError, '缺少文件'), (PermissionError, '权限不足'),
                         (json.JSONDecodeError, 'JSON 格式错误'), (KeyError, '缺少字段'),
                         (sqlite3.Error, 'SQLite 读取或校验失败'), (ValueError, '值或格式校验失败'),
                         (TypeError, '数据类型异常'), (OSError, '文件或网络操作失败')):
        if isinstance(exc, kind):
            return reason
    return '未分类异常'


def main(full):
    report = dict(timestamp=int(time.time()), full=full, errors=[], pending=[])
    try:
        audit(receipt.HOME, receipt.LIVE, full, report)
    except Exception as exc:
        report['errors'].append(f"{report.get('stage', '审计初始化')}：{diagnostic(exc)}")
    report.update(finished=int(time.time()), status='failed' if report['errors'] else 'ok')
    for name in ('weekly' if full else 'daily', 'latest'):
        delta.save(REPORTS/(name+'.json'), report)
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report['errors']))


if __name__ == '__main__':
    raise SystemExit(main('--full' in sys.argv))
