"""Build a non-media increment on ECS. Read only the delivered files and public receipts."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

import filing
import library
import privacy
import receipt
import storage as fs
from storage import require

REPO = 'chosenecho/weimingzi_archive'
BASE = 'archive-base-2017.12.14-2026.12.26'
BASE_SHA = 'a171c706fad363561151a89f08faf1943b422ca1b8119579c6268ae6d3143681'
THREAD_SHA = '7422e87ad59493c4fb727a5a8b5695cee5ad5aa69a3ce1c654a49fdc58d9c19b'
PART_LIMIT = 450 * 1024**2
CONTROL = {'catalog.sqlite', 'CHANGES.jsonl', 'MANIFEST.json', 'SHA256SUMS.txt'}
EXT = {'.json', '.md', '.jsonl', '.xml', '.jpg', '.jpeg', '.mpo', '.png', '.webp', '.gif'} | filing.CAPTIONS
POLICY = 'non-media'


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode()


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    tmp = path.with_suffix('.new')
    tmp.write_bytes(encode(value))
    tmp.replace(path)


def asset(p):
    return dict(name=p.name, size=p.stat().st_size, sha256=fs.digest(p))


def dates(values, used):
    days = sorted({date.fromisoformat(x).isoformat() for x in values if x})
    require(days, '本批缺少可核实的资料日期，保留待核对')
    span = dict(start=days[0], end=days[-1])
    prefix = 'archive-delta-' + '-'.join(x.replace('-', '.') for x in span.values())
    tag = prefix
    n = 1
    while tag in used:
        n += 1
        tag = f'{prefix}-r{n}'
    return tag, span


def batch_dates(changes, used):
    """A refreshed profile accompanying a work is not a new publication."""
    days = [row['date'] for row in changes if row['role'] != 'profile' and row['date']]
    return dates(days or [row['date'] for row in changes], used)


def observed(p):
    """Upstream snapshot time for a standalone snapshot, never filesystem or release time."""
    if p.suffix != '.json':
        return ''
    value = read(p)
    when = value.get('fetched_at') if isinstance(value, dict) else None
    if isinstance(when, str) and 'T' in when:
        stamp = datetime.fromisoformat(when.replace('Z', '+00:00'))
        return stamp.astimezone(filing.ZONE).date().isoformat() if stamp.tzinfo else ''
    return filing.timestamp(when)


def sources(src):
    entries, _ = fs.inventory(src)
    return {k: v for k, v in entries.items() if '.biliyt' not in k.split('/')
            and Path(k).suffix.lower() not in filing.AUDIO | filing.VIDEO}


def collect(src, live, work, state, proof=None):
    """Bootstrap previously covered ECS objects once. Later compare bytes, even for late arrivals."""
    stamps = sources(src)
    seen = state['seen']
    meta = {platform: filing.Metadata(
        lambda rel, prefix=f'{platform}/{target}/': src / (prefix+rel) if prefix+rel in stamps else None)
            for platform, target in filing.TARGETS.items()}
    changes = []
    dbfile = work/'catalog.sqlite'
    shutil.copyfile(live, dbfile)
    with library.connect(work, create=True) as db:
        def owner(aid):
            ids = db.execute("SELECT code FROM works WHERE platform='bilibili' AND kind='video' AND aid=?", (aid,)).fetchall()
            return ids[0][0] if len(ids) == 1 else ''
        with db:
            for key, identity in sorted(stamps.items()):
                platform, target, rel = fs.key_parts(key)
                original = src/key
                sha = fs.digest(original)
                if proof is not None:
                    require(proof['files'].get(key) == sha, '文件与新采集交付摘要不符')
                if seen.get(key) == sha:
                    continue
                entry = filing.classify(platform, rel, meta[platform], owner)
                require(not entry.warning and entry.role not in filing.MEDIA_ROLES and
                        original.suffix.lower() in EXT, '交付存在无法安全归组的资料，已暂停')
                work_id = (platform, target, entry.kind, entry.code)
                known = db.execute('SELECT published FROM works WHERE platform=? AND target_id=? AND kind=? AND code=?',
                                   work_id).fetchone()
                seen[key] = sha
                prior = library._current(db, platform, target, rel)
                if state['bootstrap'] and prior and entry.role not in ('registry','profile'):
                    continue
                if entry.kind == 'dynamic' and rel.startswith('dynamics/'):
                    doc = src/platform/target/Path(rel).parts[0]/Path(rel).parts[1]/'dynamic.json'
                    if doc.is_file():
                        author = read(doc)['modules']['module_author']
                        require(str(author['mid']) == target.removeprefix('bili_') and
                                doc.parent.name.split(' - ')[-1] == entry.code, '动态主体或标识不符')
                if entry.kind == 'profile' and original.suffix == '.json' and original.name != 'collections.json':
                    require(str(read(original).get('uid'))==target.removeprefix('bili_'), '主页主体不符')
                decision, data, _ = privacy.inspect_file(original, key, entry.role)
                require(decision in ('original','redacted'), '公开检查未通过，未推进交付进度')
                require(not (decision == 'redacted' and entry.role == 'image'), '图片登记需要同步修正')
                privacy.ensure_public([key, entry.name, entry.code, entry.inside])
                clean = work/'input'/key
                clean.parent.mkdir(exist_ok=True, parents=True)
                clean.write_bytes(data if data is not None else original.read_bytes())
                require(fs.identity(original) == identity and fs.digest(original) == sha, '交付正在变化')
                require(privacy.inspect_file(clean, key, entry.role)[0] == 'original', '公开副本复核失败')
                public_sha = fs.digest(clean)
                if prior and prior['sha256'] == public_sha:
                    continue
                day = entry.published or (known[0] if known else '')
                if not day or (prior and entry.role in ('comment','profile')):
                    day = observed(clean) or day
                # Keep prior bytes at their existing location, including on a return to an old version.
                prior_copy = db.execute('SELECT stored_path FROM files WHERE platform=? AND target_id=? AND source_path=? AND sha256=?',
                                        (platform, target, rel, public_sha)).fetchone()
                if prior_copy:
                    db.execute('UPDATE files SET current=0 WHERE platform=? AND target_id=? AND source_path=? AND current=1',
                               (platform, target, rel))
                    db.execute('UPDATE files SET current=1 WHERE stored_path=?', (prior_copy[0],))
                    fs.materialize(clean, fs.inside(work, prior_copy[0]), clean.stat().st_size, public_sha)
                    library._work(db, platform, target, entry)
                else:
                    library._register(db, work, clean, key, entry, fs.identity(clean), public_sha, False, '')
                row = library._current(db, platform, target, rel)
                changes.append(dict(key=key, action='update' if prior else 'add', stored_path=row['stored_path'],
                                    size=row['size'], sha256=public_sha, role=entry.role, date=day))
            require(sources(src) == stamps, '交付正在变化，请重试')
            if proof is not None:
                require(receipt.approved(src, receipt.HOME) == proof, '采集批次在打包期间变化')
            db.execute("UPDATE files SET source_stamp='',stored_stamp='' WHERE source_stamp<>'' OR stored_stamp<>''")
    state['bootstrap'] = False
    return changes


def pack(work, out, changes, state):
    tag, span = batch_dates(changes, state['tags'] + state.get('reserved_tags', []))
    out.mkdir()
    groups = []
    total = 0
    for item in changes:
        require(item['size'] <= PART_LIMIT, '单文件超出分包上限，需单独处理')
        if not groups or total + item['size'] > PART_LIMIT:
            total = 0
            groups.append([])
        groups[-1].append(item)
        total += item['size']
    packages = []
    for n, group in enumerate(groups, 1):
        p = out/f'{tag}-{n:03}.zip'
        with zipfile.ZipFile(p, 'x', zipfile.ZIP_DEFLATED, allowZip64=False) as z:
            for item in group:
                item['asset'] = p.name
                z.write(work/item['stored_path'], item['stored_path'])
        packages.append(dict(**asset(p), files=len(group), uncompressed_bytes=sum(x['size'] for x in group)))
    with library.connect(work, create=True) as db:
        with db:
            db.executemany('UPDATE files SET asset=? WHERE stored_path=?', [(x['asset'],x['stored_path']) for x in changes])
        db.execute('VACUUM')
    (work/'catalog.sqlite').replace(out/'catalog.sqlite')
    (out/'CHANGES.jsonl').write_bytes(b''.join(map(encode, changes)))
    m = dict(format='weimingzi-archive', version=1, scope=POLICY, targets=filing.TARGETS,
             tag=tag, base=BASE, parent=state['tags'][-1], date_range=span, sequence=len(state['tags']),
             catalog=asset(out/'catalog.sqlite'), changes=asset(out/'CHANGES.jsonl'), packages=packages,
             files=len(changes), bytes=sum(x['size'] for x in changes), by_role=dict(Counter(x['role'] for x in changes)))
    if len({x['key'] for x in changes}) < len(changes):
        m['ordered_versions'] = True
    (out/'MANIFEST.json').write_bytes(encode(m))
    (out/'SHA256SUMS.txt').write_text(checksums(out),
                                      encoding='ascii', newline='\n')
    state['tags'].append(tag)
    return m


def checksums(out):
    # WindowsPath compares case-insensitively. The file format uses bytewise ASCII order.
    files = sorted(out.iterdir(), key=lambda p: p.name)
    return ''.join(f'{fs.digest(p)}  {p.name}\n' for p in files if p.name!='SHA256SUMS.txt')


def valid_entries(m, changes):
    if not changes or len(changes) != m['files'] or len({r['stored_path'] for r in changes}) != len(changes):
        return False
    seen = set()
    for row in changes:
        if row['key'] in seen and (m.get('ordered_versions') is not True or row['action'] != 'update'):
            return False
        seen.add(row['key'])
    return True


def validate(out):
    """Validate the transferable files again on the publishing host."""
    m = read(out/'MANIFEST.json')
    changes = [json.loads(row) for row in (out/'CHANGES.jsonl').read_bytes().splitlines()]
    stem, span = batch_dates(changes, [])
    tag = m['tag']
    require(re.fullmatch(re.escape(stem)+r'(?:-r(?:[2-9]|[1-9][0-9]+))?', tag) and
            span == m['date_range'] and m['base']==BASE and m['targets']==filing.TARGETS and
            m['scope']==POLICY and m['format']=='weimingzi-archive' and m['version']==1, '批次范围错误')
    require(m['parent']==BASE or re.fullmatch(r'archive-delta-\d{4}\.\d\d\.\d\d-\d{4}\.\d\d\.\d\d(?:-r\d+)?',m['parent']),
            '父版本异常')
    require(m['catalog']==asset(out/'catalog.sqlite') and m['changes']==asset(out/'CHANGES.jsonl'), '清单摘要不符')
    require(valid_entries(m, changes) and
            sum(c['size'] for c in changes)==m['bytes'], '变更表不符')
    names = {f'{tag}-{i:03}.zip' for i in range(1,len(m['packages'])+1)}
    require({p.name for p in out.iterdir()}==names|CONTROL, '附件集合错误')
    sums = checksums(out)
    require((out/'SHA256SUMS.txt').read_bytes()==sums.encode(), '校验和错误')
    with library.connect(out) as db:
        require(db.execute('pragma integrity_check').fetchone()[0]=='ok' and
                not db.execute('pragma foreign_key_check').fetchall(), '目录损坏')
        require(not db.execute("""SELECT 1 FROM files WHERE source_stamp<>'' OR stored_stamp<>'' OR
                storage<>'copy' OR warning<>'' OR role IN ('audio','video','music') LIMIT 1""").fetchone(), '目录含非公开记录')
        rows = {r['stored_path']:r for r in db.execute(
            "SELECT f.*,w.title FROM files f JOIN works w USING(platform,target_id,kind,code) WHERE f.asset GLOB ?",
            (tag+'-*.zip',))}
        latest = {x['key']: x['stored_path'] for x in changes}
        require({p for p,r in rows.items() if r['current']} == set(latest.values()), '末次版本与目录不符')
    by_path = {r['stored_path']:r for r in changes}
    require(len(by_path)==len(changes) and rows.keys()==by_path.keys(), '目录与变更不符')
    seen = set()
    with tempfile.TemporaryDirectory() as td:
        for i,pkg in enumerate(m['packages'],1):
            name = f'{tag}-{i:03}.zip'
            require(all(pkg[k]==v for k,v in asset(out/name).items()), '分包摘要错误')
            with zipfile.ZipFile(out/name) as z:
                require(len(z.infolist())==pkg['files'] and sum(i.file_size for i in z.infolist())==
                        pkg['uncompressed_bytes']<=PART_LIMIT, '分包大小不符')
                for member in z.infolist():
                    path = member.filename
                    item, row = by_path[path], rows[path]
                    key = item['key']
                    parts = fs.key_parts(key)
                    require(path not in seen and path.startswith('馆藏/'+parts[0]+'/'+parts[1]+'/') and
                            fs.relative(path) and Path(path).suffix.lower() in EXT and
                            parts==(row['platform'],row['target_id'],row['source_path']) and
                            item['role']==row['role'] and item['size']==row['size']==member.file_size and
                            item['asset']==row['asset']==name and item['sha256']==row['sha256'], '分包成员异常')
                    privacy.ensure_public([key, path, row['title']])
                    sample = Path(td)/'file'
                    sample.write_bytes(z.read(member))
                    require(fs.digest(sample)==item['sha256'] and privacy.inspect_file(sample,key,item['role'])[0]=='original',
                            '文件未通过复核')
                    seen.add(path)
    require(seen==by_path.keys(), '缺少文件')
    return m


def acknowledged(out):
    m = validate(out)
    req = Request(f"https://api.github.com/repos/{REPO}/releases/tags/{m['tag']}",headers={'User-Agent':'wmz-delta'})
    try:
        with urlopen(req,timeout=45) as r:
            release = json.load(r)
    except HTTPError as e:
        if e.code==404:
            return False
        raise
    expected = {p.name:('sha256:'+fs.digest(p),p.stat().st_size,'uploaded') for p in out.iterdir()}
    actual = {a['name']:(a['digest'],a['size'],a['state']) for a in release['assets']}
    require(not release['draft'] and not release['prerelease'] and release['tag_name']==m['tag'] and
            expected==actual, '远端发布不完整，保留待发批次')
    return True


def expose(pending, public):
    if public.exists():
        return
    with tarfile.open(public.with_suffix('.tmp'),'w:gz') as tar:
        for p in sorted((pending/'assets').iterdir()):
            tar.add(p,arcname=p.name,recursive=False)
    public.with_suffix('.tmp').chmod(0o644)
    public.with_suffix('.tmp').replace(public)


def covered_threads(src, index):
    """Match independent comment bundles already archived under another carrier."""
    require(fs.digest(index)==THREAD_SHA, '评论区索引与基线不符')
    threads=read(index)
    seen={}
    for key in sources(src):
        if not re.fullmatch(r'bilibili/bili_23191782/comments/\d+-\d+\.(json|md)',key):
            continue
        path=src/key
        if path.stem in threads:
            item=read(path.with_suffix('.json'))
            require(f"{item['type']}-{item['oid']}"==path.stem, '评论区标识不符')
            seen[key]=fs.digest(path)
    return seen


def cycle(src, root, *, seed=None, confirm=acknowledged, ack_only=False, thread_index=None):
    root=fs.root_path(root)
    src=fs.root_path(src)
    fs.separate(root,src)
    production = root == receipt.LIVE
    if production:
        require(src == receipt.HOME/'downloads', '正式发布只接受新采集目录')
    root.mkdir(exist_ok=True,parents=True)
    pending=root/'pending'
    live=root/'catalog.sqlite'
    marker=root/'state.json'
    public=root/'public.tar.gz'
    with fs.single_writer(root):
        require(not thread_index or seed, '仅初始化时可导入评论区索引')
        if seed:
            require(fs.digest(seed)==BASE_SHA and not marker.exists() and not pending.exists(), '基线已存在或摘要错误')
            shutil.copyfile(seed, live)
            seen=covered_threads(src,thread_index) if thread_index else {}
            save(marker, dict(tags=[BASE],seen=seen,bootstrap=True, catalog=BASE_SHA))
        if pending.exists():
            if not confirm(pending/'assets'):
                expose(pending,public)
                return 'pending'
            next_state=read(pending/'next.json')
            require(fs.digest(pending/'assets/catalog.sqlite')==next_state['catalog'], '待提交的目录不符')
            shutil.copyfile(pending/'assets/catalog.sqlite',root/'next.sqlite')
            (root/'next.sqlite').replace(live)
            save(marker,next_state)
            public.unlink(missing_ok=True)
            pending.rename(root/('done-'+next_state['tags'][-1]))
            done=root/('done-'+next_state['tags'][-1])
            for p in (done/'assets').iterdir():
                if p.name=='catalog.sqlite' or p.suffix=='.zip':
                    p.unlink()
            (done/'next.json').unlink()
        if ack_only:
            return 'confirmed'
        state=read(marker)
        require(not public.exists() and fs.digest(live)==state['catalog'], '发布进度与目录不符')
        require(state['tags'] and state['tags'][0]==BASE, '发布链未从指定公开基线开始')
        proof = receipt.approved(src, receipt.HOME) if production else None
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            work=Path(tmp)
            changes=collect(src,live,work,state,proof)
            if not changes:
                save(marker,state)
                return 'unchanged'
            if all(x['role']=='profile' and x['action']=='update' for x in changes):
                # Keep the latest snapshot for the next substantive delivery.
                return 'unchanged'
            batch=work/'batch'
            batch.mkdir()
            out=batch/'assets'
            m=pack(work,out,changes,state)
            validate(out)
            state['catalog']=m['catalog']['sha256']
            save(batch/'next.json',state)
            batch.rename(pending)
            expose(pending,public)
            return m['tag']


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('state', type=Path)
    parser.add_argument('--seed',type=Path)
    parser.add_argument('--thread-index',type=Path)
    parser.add_argument('--ack-only',action='store_true')
    args=parser.parse_args()
    print(cycle(args.source,args.state,seed=args.seed,ack_only=args.ack_only,
                thread_index=args.thread_index))
