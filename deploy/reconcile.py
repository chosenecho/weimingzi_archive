"""One-time, read-only listing comparison using the installed upstream's own client."""
from pathlib import Path
import json
import sqlite3
from biliyt.config import load_config, resolve_target
from biliyt.bilibili.archiver import BilibiliArchiver, create_bilibili_client

root=Path('/var/lib/wmz-collector')
cfg, parent=load_config(root/'config.yaml')
t=resolve_target(cfg,cfg.targets[0],parent)
assert t.id=='bili_23191782'
uid=23191782
out=root/'.state'
out.mkdir(exist_ok=True)
with sqlite3.connect((root/'baseline.sqlite').as_uri()+'?mode=ro',uri=True) as db:
    baseline={kind:set(x[0] for x in db.execute("select code from works where platform='bilibili' and kind=?",(kind,))) for kind in ('dynamic','video','article')}
with create_bilibili_client(t) as client:
    for kind in ('dynamic','article','video'):
        ids=set()
        path=out/(kind+'.json')
        if path.exists():continue
        if kind=='video':
            items=BilibiliArchiver._video_items(client,uid)
        else:
            items=BilibiliArchiver._feed_items(client,uid,kind=='dynamic')
        for o in items:
            k=str(o['id_str']) if kind=='dynamic' else ('cv'+str(o['id'])) if kind=='article' else o['bvid']
            ids.add(k)
            if len(ids)%200==0:print(kind,len(ids),flush=True)
        if not ids:raise RuntimeError('empty source listing')
        data=dict(visible=sorted(ids),known=len(baseline[kind]),missing=sorted(ids-baseline[kind]),
                  historical=sorted(baseline[kind]-ids))
        path.write_text(json.dumps(data,indent=1),encoding='utf8')
        print('checked',kind,len(ids),'missing',len(data['missing']),'retained',len(data['historical']),flush=True)
