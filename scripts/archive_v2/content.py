"""Bilibili article and dynamic projections. The original JSON remains authoritative."""

from __future__ import annotations

from html.parser import HTMLParser
import json
import re
import sqlite3
from typing import Any

from .extract import _dict, _integer, _list, _platform_time, _string, _text, article_id
from .store import ArchiveStore, canonical_json


def _url(value: Any) -> str:
    url = _string(value).strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith(("bfs/", "/bfs/")):
        return "https://i0.hdslb.com/" + url.lstrip("/")
    return url if url.lower().startswith(("https://", "http://")) else ""


def _urls(values: list[Any]) -> list[str]:
    return list(dict.fromkeys(url for value in values if (url := _url(value))))


def _pictures(items: Any, field: str = "url") -> list[Any]:
    return [_dict(item).get(field) for item in _list(items)]


def _rich(node: dict, links: list[str]) -> str:
    url = _url(node.get("jump_url"))
    if url:
        links.append(url)
    return _string(node.get("text")) or _string(node.get("orig_text")) or url


def _description(value: Any, links: list[str]) -> str:
    desc = _dict(value)
    nodes = _list(desc.get("rich_text_nodes"))
    return (
        "".join(_rich(_dict(n), links) for n in nodes).strip()
        or _string(desc.get("text")).strip()
    )


def _dynamic_part(value: dict) -> dict:
    modules = _dict(value.get("modules"))
    author = _dict(modules.get("module_author"))
    dynamic = _dict(modules.get("module_dynamic"))
    major = _dict(dynamic.get("major"))
    opus = _dict(major.get("opus"))
    links = []
    topic = _string(_dict(dynamic.get("topic")).get("name"))
    desc = _description(dynamic.get("desc"), links)
    summary = _description(opus.get("summary"), links)
    title = _string(opus.get("title"))
    chunks = [desc, topic, title, summary]
    images = _pictures(opus.get("pics"))
    images.extend(_pictures(_dict(major.get("draw")).get("items"), "src"))
    cards = []
    live = _dict(major.get("live_rcmd")).get("content")
    if isinstance(live, str):
        try:
            live = json.loads(live)
        except ValueError:
            live = {}
    sources = {k: major.get(k) for k in ("archive", "article", "common", "live", "music")}
    sources["live_rcmd"] = _dict(live).get("live_play_info")
    sources["ugc"] = _dict(dynamic.get("additional")).get("ugc")
    for kind, raw in sources.items():
        card = _dict(raw)
        if not card:
            continue
        bvid = _string(card.get("bvid"))
        url = _url(card.get("jump_url") or card.get("link"))
        if not url and kind == "archive" and bvid:
            url = f"https://www.bilibili.com/video/{bvid}"
        if url:
            links.append(url)
        covers = _urls([card.get("cover"), *_list(card.get("covers"))])
        images.extend(covers)
        card_title = _string(card.get("title"))
        description = _string(card.get("desc"))
        chunks.extend([card_title, description])
        cards.append(
            {
                "type": kind,
                "title": card_title,
                "desc": description,
                "bvid": bvid,
                "jump_url": url,
                "image_urls": covers,
            }
        )
    tips = _string(_dict(major.get("none")).get("tips"))
    chunks.append(tips)
    return {
        "id_str": "" if value.get("type") == "DYNAMIC_TYPE_NONE" or
                  _string(value.get("id_str")) == "0" else _string(value.get("id_str")),
        "visible": value.get("visible"),
        "type": _string(value.get("type")),
        "author": _string(author.get("name")),
        "author_mid": _string(author.get("mid")),
        "pub_ts": author.get("pub_ts"),
        "pub_time": _string(author.get("pub_time")),
        "tag": _string(_dict(modules.get("module_tag")).get("text")),
        "topic": topic,
        "desc": desc,
        "opus_title": title,
        "opus_summary": summary,
        "text": "\n".join(dict.fromkeys(s.strip() for s in chunks if s.strip())),
        "cards": cards,
        "tips": tips,
        "image_urls": _urls(images),
        "links": _urls(links),
    }


def extract_dynamic(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> str:
    key = _string(_dict(value).get("id_str"))
    if not key:
        return ""
    payload = _dynamic_part(value)
    stats = _dict(_dict(value.get("modules")).get("module_stat"))
    basic = _dict(value.get("basic"))
    original = value.get("orig")
    originals = []
    chunks = [payload["text"]]
    images = list(payload["image_urls"])
    while isinstance(original, dict):
        part = _dynamic_part(original)
        originals.append(part)
        images.extend(part["image_urls"])
        chunks.extend([part["author"], part["text"]])
        original = original.get("orig")
    body = "\n".join(line for line in chunks if line)
    payload.update(
        {
            "like_count": _integer(_dict(stats.get("like")).get("count")),
            "comment_count": _integer(_dict(stats.get("comment")).get("count")),
            "forward_count": _integer(_dict(stats.get("forward")).get("count")),
            "comment_oid": _string(basic.get("comment_id_str")) or key,
            "comment_type": _integer(basic.get("comment_type")) or 17,
            "has_original": bool(originals),
            "is_forward": bool(originals) or value.get("type") == "DYNAMIC_TYPE_FORWARD",
            "original": originals[0] if originals else None,
            "forwarded_ancestors": originals[1:],
            "image_urls": _urls(images),
        }
    )
    store.add_record(
        connection,
        row=row,
        kind="dynamic",
        item_key=key,
        title=body.splitlines()[0][:120] if body else f"动态 {key}",
        body=body,
        source_url=f"https://t.bilibili.com/{key}",
        published_at=_platform_time(payload["pub_ts"]),
        payload=payload,
        method="archive-v2/dynamic-json",
    )
    return key


def _nodes(items: Any, links: list[str]) -> str:
    chunks = []
    for item in _list(items):
        node = _dict(item)
        chunks.append(
            _string(_dict(node.get("word")).get("words"))
            or _rich(_dict(node.get("rich")), links)
            or _string(_dict(node.get("formula")).get("latex_content"))
            or _string(_dict(node.get("emoji")).get("text"))
            or _string(node.get("text"))
            or _string(node.get("words"))
        )
    return "".join(chunks)


def _supplement_node(node):
    word = _dict(node.get("word"))
    text = _string(word.get("words")).replace("\r\n", "\n").replace("\r", "")
    if text:
        for name, marker in (("bold", "**"), ("italic", "*"), ("strikethrough", "~~")):
            if _dict(word.get("style")).get(name):
                text = marker + text + marker
        return text
    if formula := _string(_dict(node.get("formula")).get("latex_content")).strip():
        return "$" + formula + "$"
    return _nodes([node], [])


def _opus(detail: dict, images: list, links: list[str], languages: list[str],
          supplements: list[str], incomplete: list[bool]) -> str:
    paragraphs = _dict(detail.get("content")).get("paragraphs")
    if not isinstance(paragraphs, list):
        paragraphs = []
        modules = _list(_dict(detail.get("item")).get("modules")) or _list(
            detail.get("modules")
        )
        for module in modules:
            top = _dict(_dict(module).get("module_top"))
            album = _dict(_dict(top.get("display")).get("album"))
            images.extend(_pictures(album.get("pics")))
            paragraphs.extend(
                _list(_dict(_dict(module).get("module_content")).get("paragraphs"))
            )

    lines = []
    for item in paragraphs:
        para = _dict(item)
        text = para.get("text")
        nodes = _list(_dict(text).get("nodes"))
        rendered = _nodes(nodes, links) or _string(text)
        extra = "".join(_supplement_node(_dict(n)) for n in nodes).strip()
        known = (1, 2, 3, 4, 5, 6, 7, "PARA_TYPE_TEXT", "PARA_TYPE_PIC", "PARA_TYPE_LINE",
                 "PARA_TYPE_QUOTE", "PARA_TYPE_LIST", "PARA_TYPE_LINK_CARD", "PARA_TYPE_CODE")
        if (not extra and para.get("para_type") not in known) or any(
            isinstance(node, dict) and not isinstance(node.get("word"), dict)
            and not _supplement_node(node).strip() for node in nodes
        ):
            incomplete.append(True)
        if rendered:
            fmt = _dict(para.get("format"))
            listing_format = _dict(fmt.get("list_format"))
            if listing_format:
                order = _integer(listing_format.get("order"))
                level = max(1, min(16, _integer(listing_format.get("level")) or 1))
                rendered = "  " * (level - 1) + (f"{order}. " if order else "- ") + rendered
            lines.append(rendered)
            if para.get("para_type") not in (1, 4, "PARA_TYPE_TEXT", "PARA_TYPE_QUOTE"):
                supplements.append(markdown_text(extra))
        images.extend(_pictures(_dict(para.get("pic")).get("pics")))
        listing = _dict(para.get("list"))
        for index, entry in enumerate(_list(listing.get("items")), 1):
            content = _nodes(_dict(entry).get("nodes"), links)
            if content.strip():
                prefix = f"{index}." if _integer(listing.get("style")) == 1 else "-"
                lines.append(f"{prefix} {content}")
        card = _dict(_dict(para.get("link_card")).get("card"))
        if card:
            url = _url(card.get("jump_url"))
            if url:
                links.append(url)
            lines.append(_string(card.get("title")) or url)
        code = _dict(para.get("code"))
        if content := _string(code.get("content")):
            languages.append(_string(code.get("lang")))
            lines.append(content)
    return "\n".join(line for line in lines if line.strip()).strip()


class _ArticleHTML(HTMLParser):
    """Prefer a holder, then an article element, then standalone fragments."""

    blocks = set(
        "div section article p br hr li blockquote h1 h2 h3 h4 h5 h6 pre tr".split()
    )
    excluded = set(
        "head script style template noscript nav footer header aside iframe".split()
    )

    def __init__(self):
        super().__init__()
        self.chunks = []
        self.images = []
        self.links = []
        self.skip = []
        self.container = ""
        self.depth = 0
        self.priority = 0
        self.page = False

    def handle_starttag(self, tag, attrs):
        if tag in self.excluded:
            self.skip.append(tag)
        if self.skip:
            return
        if tag in ("html", "body"):
            self.page = True
        attrs = dict(attrs)
        holder = attrs.get("id") == "read-article-holder" or "article-holder" in (
            attrs.get("class") or ""
        )
        priority = 2 if holder else int(tag == "article")
        if priority > self.priority:
            self.chunks.clear()
            self.images.clear()
            self.links.clear()
            self.container = tag
            self.priority = priority
            self.depth = 1
        elif self.priority and not self.depth:
            return
        elif tag == self.container:
            self.depth += 1
        if tag in self.blocks:
            self.chunks.append("\n")
        if tag == "img":
            self.images.append(attrs.get("data-src") or attrs.get("src"))
        if tag == "a":
            self.links.append(attrs.get("href"))

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
            return
        if tag == self.container and self.depth:
            self.depth -= 1
        if tag in self.blocks:
            self.chunks.append("\n")

    def handle_data(self, data):
        if not self.skip and (self.depth or not self.priority):
            self.chunks.append(re.sub(r"\s+", " ", data))

    def body(self):
        if self.page and not self.priority:
            return ""
        lines = "".join(self.chunks).replace("\xa0", " ").splitlines()
        return "\n".join(line.strip() for line in lines if line.strip())


def markdown_text(md: str) -> str:
    md = md.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", md)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s*#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*>\s?", "", text, flags=re.MULTILINE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _complete(text, additions):
    for line in additions:
        plain = line.strip()
        if plain and plain not in text:
            text = (text + "\n" + line).strip()
    return text


def refresh_articles(store, db, delivery_id=None):
    """Resolve Markdown edits within the lifetime of each article JSON version."""
    touched = set()
    paths = db.execute("""
        SELECT DISTINCT f.platform,f.target_id,f.relpath FROM file_versions f
        JOIN file_seen s ON s.file_version_id=f.id
        WHERE (? IS NULL OR s.delivery_id=?) AND
              (f.relpath LIKE '%/article.json' OR f.relpath LIKE '%/article.md')
    """, (delivery_id, delivery_id))
    for platform, target, stem in {(p, t, path.rsplit(".", 1)[0]) for p, t, path in paths}:
        current = markdown = article_key = None
        versions = {}
        for row in db.execute("""
            SELECT f.id,f.sha256,f.role,r.item_key FROM file_versions f
            LEFT JOIN records r ON r.file_version_id=f.id AND r.kind='article'
            JOIN file_seen s ON s.file_version_id=f.id JOIN deliveries d ON d.id=s.delivery_id
            WHERE f.platform=? AND f.target_id=? AND f.relpath IN (?,?)
            ORDER BY d.sequence,d.id,f.role
        """, (platform, target, stem + ".json", stem + ".md")):
            if row["role"] == "json":
                if current is not None and article_key != row["item_key"]:
                    markdown = None
                article_key = row["item_key"]
                current = row["id"]
            elif row["role"] == "markdown":
                markdown = row
            if current is not None:
                versions[current] = markdown
        for version, sidecar in versions.items():
            record = db.execute("""
                SELECT id,item_key,payload_json FROM records
                WHERE file_version_id=? AND kind='article'
            """, (version,)).fetchone()
            if not record:
                continue
            data = json.loads(record["payload_json"])
            if data.get("markdown_sha256") == (sidecar and sidecar["sha256"]):
                continue
            data["body"] = data.pop("json_body", data["body"])
            data["body_source"] = data.pop("json_body_source", data["body_source"])
            data.pop("markdown_sha256", None)
            text = markdown_text(_text(store, sidecar)) if sidecar else ""
            if text:
                text = _complete(text, data.get("supplements", []))
                data.update(json_body=data["body"], json_body_source=data["body_source"],
                            body=text, body_source="markdown", markdown_sha256=sidecar["sha256"])
            db.execute("UPDATE records SET body=?,payload_json=? WHERE id=?",
                       (data["body"] or data["summary"], canonical_json(data), record["id"]))
            touched.add((platform, target, "article", record["item_key"]))
    return touched


def extract_article(
    store: ArchiveStore, connection: sqlite3.Connection, row: sqlite3.Row, value: Any
) -> str:
    key = article_id(_dict(value))
    if not key:
        return ""
    meta = _dict(value.get("meta"))
    view = _dict(value.get("view"))
    author = _dict(meta.get("author"))
    stats = _dict(meta.get("stats"))
    images, links = [], []
    languages = []
    source = "opus"
    for detail in (value.get("opus_detail"), view.get("opus")):
        supplements, incomplete = [], []
        body = _opus(_dict(detail), images, links, languages, supplements, incomplete)
        if body.strip():
            break
    for fragment in (value.get("html_text"), view.get("content"),
                     _dict(value.get("opus_detail")).get("h5_content")):
        if not _string(fragment).strip():
            continue
        html = _ArticleHTML()
        try:
            html.feed(_string(fragment))
            html.close()
        except AssertionError:
            continue
        if html.priority or not html.page:
            images.extend(html.images)
        if incomplete and html.body():
            extras = html.body().splitlines()
            supplements.extend(extras)
            if body.strip():
                body = _complete(body, extras)
        if not body.strip():
            body = html.body()
            source = "html"
            if body:
                links.extend(html.links)
        if body.strip() and (not incomplete or html.body()):
            break
    summary = _string(meta.get("summary"))
    if not body:
        source = "summary" if summary.strip() else "metadata"
    covers = _urls(
        _list(meta.get("origin_image_urls")) or _list(meta.get("image_urls"))
    )
    payload = {
        "cv_id": key,
        "opus_id": _string(
            value.get("opus_id")
            or _dict(value.get("opus_detail")).get("opus_id")
            or meta.get("dyn_id_str")
            or meta.get("opus_id")
            or view.get("dyn_id_str")
        ),
        "fetched_at": _string(value.get("fetched_at")),
        "title": _string(meta.get("title")),
        "author": _string(author.get("name")),
        "author_mid": _string(author.get("mid")),
        "category": _string(_dict(meta.get("category")).get("name")),
        "publish_time": meta.get("publish_time"),
        "words": _integer(meta.get("words")),
        "summary": summary,
        "body": body,
        "body_source": source,
        "supplements": supplements,
        "code_languages": languages,
        "cover_urls": covers,
        "image_urls": _urls(images + covers),
        "links": _urls(links),
        "view_count": _integer(stats.get("view")),
        "like_count": _integer(stats.get("like")),
        "reply_count": _integer(stats.get("reply")),
    }
    store.add_record(
        connection,
        row=row,
        kind="article",
        item_key=key,
        title=payload["title"],
        body=body or summary,
        source_url=f"https://www.bilibili.com/read/cv{key}",
        published_at=_platform_time(meta.get("publish_time")),
        payload=payload,
        method="archive-v2/article-json",
    )
    return key
