"""GitHub-hosted half of the non-media delivery. No personal token or collector credentials."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

from delta import BASE, BASE_END, CONTROL, REPO, asset, validate
from github_release import GitHub
from storage import require


def fetch(dest):
    """A forced-command SSH reader can only return the last sealed batch."""
    secret = json.loads(os.environ.pop('WMZ_FEED_SSH'))
    host = secret['host']
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]*', host), 'invalid feed address')
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        identity = folder/'identity'
        hosts = folder/'hosts'
        identity.write_text(secret['key'], encoding='ascii')
        identity.chmod(0o600)
        hosts.write_text(secret['known'], encoding='ascii')
        data = folder/'data'
        with data.open('wb') as stream:
            proc = subprocess.run(['ssh', '-F', '/dev/null', '-T', '-i', str(identity),
                '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes',
                '-o', 'ConnectTimeout=30', '-o', 'ConnectionAttempts=3', '-o', 'ServerAliveInterval=20',
                '-o', f'UserKnownHostsFile={hosts}', 'wmzfeed@'+host],
                stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.DEVNULL, timeout=1200)
        require(proc.returncode==0, 'feed transfer failed')
        if data.stat().st_size==9 and data.read_bytes()==b'NO_BATCH\n':
            print('No pending delivery')
            return
        dest.mkdir(exist_ok=False)
        total=0
        with tarfile.open(data, 'r|gz') as tar:
            for member in tar:
                total+=member.size
                require(member.isreg() and not member.issparse() and 0<member.size<2**31 and total<4*2**30,
                        'invalid transfer size or type')
                require(member.name in CONTROL or
                        re.fullmatch(r'archive-delta-[0-9.r-]+-\d{3}\.zip',member.name), 'unexpected filename')
                with tar.extractfile(member) as source, (dest/member.name).open('xb') as out:
                    shutil.copyfileobj(source,out)
    print('Verified',validate(dest)['tag'])


def description(m):
    a,b = m['date_range']['start'],m['date_range']['end']
    label='历史补件' if b<=BASE_END else '增量'
    additions=[]
    for role, name in [('dynamic','动态文件'),('article','专栏文件'),('metadata','元数据'),('subtitle','字幕'),
                       ('danmaku','弹幕'),('comment','评论文件'),('profile','主页文件'),('image','图片'),
                       ('thumbnail','封面'),('registry','登记表')]:
        if role in m['by_role']:
            additions.append(f"{name} {m['by_role'][role]:,} 份")
    breakdown='、'.join(additions)
    title=f'[归档 · 非音视频资料{label}] {a} ~ {b}'
    base=f'https://github.com/{REPO}/releases/tag/'
    top=Path(__file__).resolve().parent.parent
    warning=(top/'README.md').read_text(encoding='utf8').split('> [!WARNING]',1)[1].split('\n\n',1)[0]
    warning=warning.replace('](archive/',f'](https://github.com/{REPO}/blob/main/archive/')
    body=f"""> [!WARNING]{warning}

**资料日期 {a} ~ {b}**。本批共 {m['files']:,} 份非音视频资料，解压后 {m['bytes']:,} 字节。不含视频或音频文件。

{breakdown}。按文件计数，同一条动态的 JSON 和 Markdown 分开计算。

日期按本批作品的发表时间统计。独立更新的快照以资料中记录的采集时间为准。附件随所属作品归档。

[非音视频资料基线]({base}{BASE}) · [上一批]({base}{m['parent']})

- 只看本批时，直接打开本页的 ZIP。逐件清单见 `CHANGES.jsonl`。
- 接续收藏时，将本批 ZIP 解压至原馆藏根目录，保持 `馆藏/` 层级。目录数据库包含基线和截至本批的全部登记项。核对 `SHA256SUMS.txt` 后使用新版 `catalog.sqlite`。此前的文件仍保留在原位置。
- 首次取回全部非音视频资料时，从基线开始按上一批链接依次取齐各批 ZIP，并使用最新目录。GitHub 自动附带的源码包不含资料。
- 同路径的历史版本可在 `files` 表按 `source_path` 查询。共用图片的登记表按批保存，查看早期图片时请使用对应批次的登记表。
"""
    return title,body


def publish(dest, revision, hub):
    if not dest.exists():
        print('No batch, no release')
        return
    m=validate(dest)
    title,body=description(m)
    tag=m['tag']
    wanted={p.name:asset(p) for p in dest.iterdir()}
    parent=hub.find(m['parent'])
    require(parent and not parent['draft'] and not parent['prerelease'], 'missing parent')
    row=hub.find(tag)
    if not row:
        require(not subprocess.check_output(['git','ls-remote','--tags',f'https://github.com/{REPO}.git','refs/tags/'+tag]),
                'tag occupied')
        row=hub.create(tag,revision,title,body)
    require(row['name']==title and row['tag_name']==tag and not row['prerelease'] and
            row['body'].replace('\r\n','\n').strip()==body.strip(),'unrelated release or draft')
    rid=row['id']
    def check(partial=False):
        available={r['name']:r for r in hub.assets(rid)}
        require(available.keys()<=wanted.keys() and (partial or available.keys()==wanted.keys()),'asset mismatch')
        for name,item in available.items():
            hub.verify(item,wanted[name])
        return available
    if row['draft']:
        present=check(partial=True)
        for name,spec in wanted.items():
            if name not in present:
                hub.verify(hub.upload(rid,dest/name),spec)
        check()
        hub.publish(rid,tag)
    published=hub.get(rid)
    require(published['tag_name']==tag and not published['draft'] and not published['prerelease'],'not public')
    check()
    print('Published and verified',published['html_url'],len(wanted))


if __name__=='__main__':
    directory=Path(os.environ['RUNNER_TEMP'])/'shipment'
    if sys.argv[1]=='fetch':
        fetch(directory)
    elif sys.argv[1]=='publish':
        require(os.environ['GITHUB_REPOSITORY'].lower()==REPO and os.environ['GITHUB_REF']=='refs/heads/main',
                'unexpected repository or branch')
        publish(directory,os.environ['GITHUB_SHA'],GitHub(REPO))
    else:
        raise ValueError('unknown step')
