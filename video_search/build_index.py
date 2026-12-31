"""Build a local, disposable paragraph index from the restored polished release."""
import hashlib
import re
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / ".state/video-search/search.db"
PLATFORMS = {"bili_23191782": "bilibili", "yt_wujixuanshi": "youtube"}


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def grams(text):
    # ASCII tokens keep punctuation and Chinese character pairs intact in FTS5.
    s = text.casefold()
    return " ".join({s[i:i+2].encode().hex() for i in range(len(s)-1)})


def paragraphs(md):
    for i, block in enumerate(re.split(r"\n[ \t]*\n+", md.strip())):
        if block.strip() and not (i == 0 and block.startswith("# ")):
            yield block.strip()


PART = re.compile(r"^## P([0-9]+)\b([^\n]*)", re.MULTILINE)


def split_video(vid, group, title, url, md, count):
    """Use the published part numbers, never a number inferred from a title."""
    if count == 1:
        yield vid, title, url, None, md
        return
    headings = list(PART.finditer(md))
    if (group != "bili_23191782" or not isinstance(count, int) or count < 2
            or [int(m[1]) for m in headings] != list(range(1, count + 1))
            or any(paragraphs(md[:headings[0].start()]))):
        raise ValueError(f"Invalid part boundaries for {vid}")
    link = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(link.query, keep_blank_values=True) if k != "p"]
    for n, heading in enumerate(headings, 1):
        end = headings[n].start() if n < count else len(md)
        section = md[heading.end():end].strip()
        label = heading[0][3:].strip()
        part_url = link._replace(query=urlencode(query + [("p", str(n))])).geturl()
        yield f"{vid}_p{n}", f"{title} {label}", part_url, n, section


def build(root=ROOT, output=INDEX):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        tmp = Path(folder) / "index.db"
        src = readonly(root / "data/db/polished.db")
        db = sqlite3.connect(tmp)
        try:
            db.executescript("""
                CREATE TABLE videos(video_id TEXT PRIMARY KEY, platform, title, date, url, status, part INTEGER);
                CREATE TABLE passages(video_id, paragraph, text, UNIQUE(video_id, paragraph));
                CREATE VIRTUAL TABLE pairs USING fts5(tokens, content='', detail=none);
            """)
            columns = {r[1] for r in src.execute("PRAGMA table_info(polished_documents)")}
            parts = "part_count" if "part_count" in columns else "1"
            rows = src.execute(f"""SELECT video_id, source_group, title, upload_date,
                                  source_url, status, polished_md_path, output_sha256, {parts}
                                  FROM polished_documents""")
            count = total = 0
            for vid, group, title, date, url, status, path, digest, part_count in rows:
                file = (root / path).resolve()
                if not file.is_relative_to((root / "data/polished" / group).resolve()) or file.suffix != ".md":
                    raise ValueError(f"Invalid manuscript path for {vid}")
                raw = file.read_bytes()
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError(f"Checksum mismatch for {vid}")
                md = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
                for item, name, link, part, text in split_video(vid, group, title, url, md, part_count):
                    db.execute("INSERT INTO videos VALUES(?,?,?,?,?,?,?)",
                               (item, PLATFORMS[group], name, date, link, status, part))
                    count += 1
                    start = total
                    for n, body in enumerate(paragraphs(text), 1):
                        pid = db.execute("INSERT INTO passages VALUES(?,?,?)", (item, n, body)).lastrowid
                        db.execute("INSERT INTO pairs(rowid,tokens) VALUES(?,?)", (pid, grams(body)))
                        total += 1
                    if total == start:
                        raise ValueError(f"Empty manuscript for {item}")
            if not total:
                raise ValueError("No paragraphs found")
            db.commit()
        finally:
            src.close()
            db.close()
        tmp.replace(output)
        return count, total


if __name__ == "__main__":
    print("Videos, paragraphs:", build())
