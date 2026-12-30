"""Initialize an empty collector exclusively from the published non-media catalog."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import yaml
from biliyt.config import load_config
from biliyt.state import StateStore

HOME=Path('/var/lib/wmz-collector')
TARGET='bili_23191782'
seed=HOME/'baseline.sqlite'
if not __debug__ or hashlib.sha256(seed.read_bytes()).hexdigest()!='a171c706fad363561151a89f08faf1943b422ca1b8119579c6268ae6d3143681':
    raise RuntimeError('Invalid seed or optimized Python')
index=HOME/'.state/threads.json'
if hashlib.sha256(index.read_bytes()).hexdigest()!='7422e87ad59493c4fb727a5a8b5695cee5ad5aa69a3ce1c654a49fdc58d9c19b':
    raise RuntimeError('Invalid thread index')
threads=json.loads(index.read_bytes())
covered={'video:'+k[2:] for k in threads if k.startswith('1-')}
if sys.argv[1:]==['--complete-comments']:
    state=StateStore(HOME/'state')
    missing=covered-state.read_namespace_archive(TARGET,'comments')
    for key in sorted(missing):
        state.append_namespace_archive(TARGET,'comments',key)
    print('Previously covered threads recorded:',len(missing))
    sys.exit(0)
assert not (HOME/'state').exists() and not (HOME/'downloads').exists() and not (HOME/'config.yaml').exists()
cfg=yaml.safe_load(Path('/opt/wmz-collector/current/config.example.yaml').read_text())
cfg['paths'].update(download_dir=str(HOME/'downloads'),state_dir=str(HOME/'state'))
cfg['media'].update(write_video=False,write_audio=False,write_danmaku=True)
cfg['filters'].update(recent_limit=30,early_stop_after=3)
b=cfg['platforms']['bilibili']
b['auth']['cookies_file']=str(HOME/'auth'/'bilibili.txt')
b['archive'].update(profile=True,collection_members=True,dynamics=True,articles=True,articles_limit=None,
                    dynamics_limit=None,download_images=True,favorites=False,music=False,card_images=True)
b['archive']['comments'].update(enabled=True,refresh_recent_days=0,download_images=True)
cfg['targets']=[dict(id=TARGET,name='未明子',platform='bilibili',source='https://space.bilibili.com/23191782',enabled=True)]
config=HOME/'config.yaml'
config.write_text(yaml.safe_dump(cfg,allow_unicode=True,sort_keys=False),encoding='utf-8')
load_config(config)
state=StateStore(HOME/'state')
with sqlite3.connect(seed.as_uri()+'?mode=ro',uri=True) as db:
    ids={kind:{r[0] for r in db.execute("SELECT code FROM works WHERE platform='bilibili' AND kind=?",(kind,))}
         for kind in ['video','dynamic','article']}
    parts={code+('_'+part.lower() if part else '') for code,part in db.execute(
            "SELECT code,part FROM inventory WHERE platform='bilibili' AND role='metadata' AND kind='video'")}
    assert len(parts)==2031 and len(ids['video'])==1735
    state.archive_path(TARGET).write_text(''.join('bilibili '+v+'\n' for v in sorted(ids['video'] | parts)),encoding='utf8')
    for kind in ('dynamic','article'):
        state.namespace_archive_path(TARGET,kind+'s').write_text(''.join(k+'\n' for k in sorted(ids[kind])),encoding='utf8')
    comments=covered.copy()
    for kind,code,aid,path in db.execute("""SELECT f.kind,f.code,w.aid,f.source_path
            FROM files f JOIN works w USING(platform,target_id,kind,code)
            WHERE f.platform='bilibili' AND f.current=1 AND f.role='comment'
            AND f.source_path LIKE '%.json'"""):
        if path.startswith('comments/1-'):
            comments.add('video:'+Path(path).stem[2:])
        elif kind=='video' and aid:
            comments.add('video:'+aid)
        elif kind=='article':
            comments.add('article:'+code.removeprefix('cv'))
    state.namespace_archive_path(TARGET,'comments').write_text(''.join(k+'\n' for k in sorted(comments)),encoding='utf8')
print({k:len(v) for k,v in ids.items()})
