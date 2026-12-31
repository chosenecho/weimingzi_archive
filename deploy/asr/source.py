from pathlib import Path
import json, sqlite3, os, sys, re, datetime
from biliyt.config import load_config, resolve_target
from biliyt.bilibili.archiver import create_bilibili_client
from biliyt.options import build_probe_opts
from yt_dlp import YoutubeDL

h = Path("/var/lib/wmz-asr")
cfg, parent = load_config(h / "config.yaml")
target = resolve_target(cfg, cfg.targets[0], parent)
assert target.id == "bili_23191782"
db = sqlite3.connect(h / "jobs.sqlite")
since = int(db.execute("select v from meta where k='since'").fetchone()[0])


def scan():
    with create_bilibili_client(target) as client:
        for pn in range(1, 101):
            vs = client.get_videos_page(23191782, pn=pn)["list"]["vlist"]
            if not vs and pn == 1:
                raise RuntimeError("empty listing")
            for video in vs:
                if int(video["created"]) < since:
                    continue
                bv = video["bvid"]
                if not re.fullmatch(r"BV[A-Za-z0-9]{10}", bv):
                    raise ValueError("bad BV")
                v = client.get_video_view(bv)
                if (
                    v["bvid"] != bv
                    or int(v["owner"]["mid"]) != 23191782
                    or int(v["pubdate"]) < since
                ):
                    continue
                pub = (
                    datetime.datetime.fromtimestamp(
                        v["pubdate"], datetime.timezone(datetime.timedelta(hours=8))
                    )
                    .date()
                    .isoformat()
                )
                for part in v["pages"]:
                    multiple = len(v["pages"]) > 1
                    item = bv + (f"_p{int(part['page'])}" if multiple else "")
                    title = v["title"] + (" " + part["part"] if multiple else "")
                    if not db.execute(
                        "select 1 from baseline where g=? and item=?", (target.id, item)
                    ).fetchone():
                        with db:
                            db.execute(
                                "insert or ignore into queue values(?,?,?,?,'new',null)",
                                (item, pub, title[:240], part["duration"]),
                            )
            if len(vs) < 30 or all(int(v["created"]) < since for v in vs):
                break
    print(
        "visible page checked, unprocessed:",
        db.execute("select count(*) from queue where phase='new'").fetchone()[0],
    )


def acquire(item):
    assert re.fullmatch(r"BV[A-Za-z0-9]{10}(_p[1-9][0-9]*)?", item)
    key, _, index = item.partition("_p")
    with create_bilibili_client(target) as c:
        v = c.get_video_view(key)
        assert v["bvid"] == key and int(v["owner"]["mid"]) == 23191782
        part = v["pages"][int(index or "1") - 1]
        assert int(part["page"]) == int(index or "1")
        if not index and len(v["pages"]) != 1:
            raise ValueError("parts changed")
        if len(sys.argv) < 3 or sys.argv[2] != "qa":
            assert v["pubdate"] >= since
    path = h / ("qa/source" if len(sys.argv) > 2 else "inputs") / item
    path.mkdir(parents=True, exist_ok=True)
    opts = build_probe_opts(target, full=True)
    opts.update(
        skip_download=False,
        extract_flat=False,
        ignoreerrors=False,
        noplaylist=True,
        outtmpl=str(path / "media.%(ext)s"),
        format="bestaudio/best",
        overwrites=False,
        max_filesize=2 * 1024**3,
        quiet=True,
    )
    with YoutubeDL(opts) as y:
        info = y.extract_info(
            "https://www.bilibili.com/video/" + key + "?p=" + (index or "1"),
            download=False,
        )
        assert (
            str(info["id"]).split("_p")[0] == key
            and abs(float(info["duration"]) - part["duration"]) < 4
        )
        if index:
            assert str(info["id"]) == item or str(info.get("playlist_index")) == index
        y.process_info(info)
        src = Path(y.prepare_filename(info))
        assert src.parent == path and src.is_file() and not src.is_symlink()
    marker = path / ".source"
    tmp = path / ".source.tmp"
    tmp.write_text(src.name, encoding="utf8")
    tmp.replace(marker)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        scan()
    else:
        acquire(sys.argv[1])
