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

from delta import CONTROL, REPO, asset, validate
from github_release import GitHub, release_text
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
        unpack_file(data,dest)

def unpack(raw,dest):
    with tempfile.TemporaryDirectory() as tmp:
        data=Path(tmp)/'packet'
        data.write_bytes(raw)
        unpack_file(data,dest)

def unpack_file(data,dest):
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


def description(m, dest):
    from release_notes import archive_notes
    a,b = m['date_range']['start'],m['date_range']['end']
    return release_text(f'[归档 · 非音视频资料增量] {a} ~ {b}'), archive_notes(dest,m)


def publish(dest, revision, hub):
    if not dest.exists():
        print('No batch, no release')
        return
    m=validate(dest)
    title,body=description(m,dest)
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
