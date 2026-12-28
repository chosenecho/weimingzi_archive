"""Read a public snapshot to build browsing pages or a disposable local index."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections import defaultdict
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path, PureWindowsPath

_TARGETS = {"bilibili": "bili_23191782", "youtube": "yt_wujixuanshi"}
_PLATFORMS = {"bilibili": "哔哩哔哩", "youtube": "YouTube"}
_COLUMNS = {
    "work": "投稿", "video": "视频与分 P", "profile": "主页",
    "collection": "合集与系列", "favorite": "收藏夹", "dynamic": "动态",
    "article": "专栏", "audio": "独立音乐", "comment": "精选评论区",
    "youtube_comment": "精选评论区", "community": "社区帖", "other": "未归组文件",
}
_ROLES = {
    "video": "视频", "audio": "外置音轨", "music": "独立音乐音频",
    "subtitle": "字幕", "danmaku": "弹幕", "thumbnail": "封面", "metadata": "元数据",
    "profile": "主页", "collection": "合集", "favorite": "收藏夹",
    "dynamic": "动态", "article": "专栏", "comment": "评论", "comment_status": "评论状态",
    "community": "社区帖", "image": "配图", "registry": "登记表", "evidence": "证据",
    "other": "其他",
}
_KINDS = ("video", "subtitle", "dynamic", "article", "comment", "audio",
          "youtube_comment", "community")
_PAGE_SIZE = 40


def _local(path: Path) -> Path:
    """Reject links (including Windows junctions) throughout the supplied path."""
    path = Path(path)
    if ".." in path.parts or path.drive.startswith("\\\\"):
        raise ValueError("需要无跳转的本地路径")
    path = path.absolute()
    for node in (*reversed(path.parents), path):
        try:
            info = node.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("路径包含链接或重解析点")
    return path


def _check_key(key, row):
    platform, target, path = row["platform"], row["target_id"], row["path"]
    if platform not in _TARGETS or target != _TARGETS[platform] or key != f"{platform}/{target}/{path}":
        raise ValueError("文件键与归档目标不符")
    for component in path.split("/"):
        if (not component or component.endswith((".", " ")) or PureWindowsPath(component).is_reserved()
                or re.search(r'[\\:\x00-\x1f<>"|?*]', component)):
            raise ValueError("无效的归档路径")


def _identifier(item):
    return item["platform"], item["target_id"], item["kind"], str(item["id"])


def _check_item(item, files):
    platform, target, kind, _ = _identifier(item)
    if platform not in _TARGETS or target != _TARGETS[platform] or kind not in _COLUMNS:
        raise ValueError("未知归档目标或栏目")
    for key in item["files"]:
        if key not in files or not key.startswith(f"{platform}/{target}/"):
            raise ValueError("文件引用缺失或跨目标")


def _safe_name(name):
    if (not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name)
            or name.endswith(".") or _PRIVATE.search(name)):
        raise ValueError("无效的发布名称")
    return name


# Only allow public page links, never a resource URL, arbitrary query or fragment.
_PAGE_URL = re.compile(
    r"https://(?:(?:(?:www|t|space|m|live)\.)?bilibili\.com/[\w./-]+(?:\?p=\d+)?"
    r"|(?:www\.)?youtube\.com/(?:watch\?v=[\w-]+|(?:post|channel|shorts)/[\w-]+|@[\w.-]+)"
    r"|youtu\.be/[\w-]+)", re.ASCII)
_PRIVATE = re.compile(
    r"(?i)(?:[a-z]:[\\/]|\\\\|/(?:home|opt|users|root|mnt|var|tmp|etc)/|https?[:：]|www\."
    r"|localhost|modal\.run|127\.0\.0\.1|192\.168\.|10\.\d+\.\d+\.|172\.(?:1[6-9]|2\d|3[01])\."
    r"|cookie|authorization|bearer\s|sessdata|sync_runs|gh[pousr]_[\w]{12,}|github_pat_|javascript:"
    r"|(?:token|key|password|secret|signature|sign|auth|session|credential)\s*[=:])")


def _source(item):
    url = item.get("url") or ""
    if not isinstance(url, str) or not _PAGE_URL.fullmatch(url) or ".." in url:
        return ""
    return "" if _PRIVATE.search(url.split("/", 3)[3]) else url


def _label(value):
    text = " ".join(str(value).split())
    text = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]", "", text)
    if _PRIVATE.search(text):
        return "〔已隐藏〕"
    return re.sub(r"[\\\[\]!\x60*~|@$#]", lambda m: f"&#{ord(m[0])};", html.escape(text))


def _file_line(row, prefix):
    role = _ROLES[row["role"]]
    if row.get("language"):
        role += " " + _label(row["language"])
    if row.get("redacted"):
        role += " · 脱敏副本"
    parts = sorted(row["parts"], key=lambda p: p["position"])
    links = []
    for number, part in enumerate(parts, 1):
        release = _safe_name(part["release"])
        name = _safe_name(part["volume"])
        label = f"{release}/{name}"
        if len(parts) > 1:
            label = f"段 {number}/{len(parts)} · 偏移 {int(part['position'])} · {int(part['length'])} B · {label}"
        member_path = part["member"]
        direct_name = f"downloads/{row['platform']}/{row['target_id']}/{row['path']}"
        member = "" if member_path in (row["path"], direct_name) else f"（成员 {_label(member_path)}）"
        links.append(f"[{label}]({prefix}/{release}/{name}){member}")
    return f"- {role} · {_label(row['path'])} · {int(row['size']):,} B · " + ("，".join(links) or "无数据段")


def _details(item, files):
    roles = {files[key]["role"] for key in item["files"]}
    meta = item.get("meta", {})
    if item["kind"] == "youtube_comment":
        labels = {"saved": "有精选正文", "empty": "有效空结果", "closed": "评论已关闭",
                  "restricted": "访问受限", "top_unavailable": "只返回热门标题"}
        status = labels.get(meta.get("status"), "未见状态")
        yield "评论检查结果为" + status + ("（部分结果）" if meta.get("partial") else "")
        if meta.get("at") and meta.get("status_at") and meta["at"] != meta["status_at"]:
            yield f"正文采于 {_label(meta['at'])}，状态检查于 {_label(meta['status_at'])}，分属两次采集。"
    if item["kind"] in ("comment", "youtube_comment") and "root_count" in meta:
        yield f"已存精选主评论 {int(meta['root_count']):,} 条，回复 {int(meta['reply_count']):,} 条。"
        if item["kind"] == "comment":
            comments = meta.get("comments", [])
            present = {row["id"] for row in comments}
            absent_parents = sum(row["parent"] != "root" and row["parent"] not in present
                                 for row in comments)
            if absent_parents:
                yield f"其中 {absent_parents:,} 条回复的直接父评论未收录，保留原父评论标识。"
    if item["kind"] == "audio" and meta.get("dynamic"):
        yield "登记关联动态 " + _label(meta["dynamic"])
    if meta.get("images"):
        unavailable = sum(ref.get("status") in ("missing", "unresolved", "unavailable")
                          for ref in meta["images"])
        yield f"图片引用 {len(meta['images']):,} 处" + (
            f"，其中 {unavailable} 处未取得完整原图。预览与渲染件单列为证据。" if unavailable else "。")
    expected = {
        "video": ["video", "audio", "subtitle", "thumbnail", "metadata"],
        "audio": ["music", "thumbnail", "metadata"],
        "youtube_comment": ["comment_status"],
    }.get(item["kind"], [])
    if item["platform"] == "bilibili" and item["kind"] == "video":
        expected.append("danmaku")
    absent = [_ROLES[role] for role in expected if role not in roles]
    if item["kind"] in ("comment", "youtube_comment"):
        if not any(files[k]["role"] == "comment" and k.lower().endswith(".json") for k in item["files"]):
            absent.append("评论正文包")
    if absent:
        yield "本版未见" + "、".join(absent)


def _entry(item, anchor, pages, parents, files, prefix):
    platform, target, kind, ident = _identifier(item)
    title = _label(item["title"]) or _COLUMNS[kind]
    date = _label(item.get("date") or "日期不明")
    yield f'<a name="{anchor}"></a>\n\n### {title} · {_label(ident)}'
    source = _source(item)
    yield f"{date} · {target}" + (f" · [原页面]({source})" if source else "")
    for relation, keys in (("归属", parents[_identifier(item)]),
                           ("包含", [(platform, target, link["kind"], str(link["id"]))
                                     for link in item.get("links", [])])):
        if keys:
            yield relation + " " + "、".join(
                f"[{_COLUMNS[k[2]]} {_label(k[3])}]({pages[k]})" for k in keys)
    yield from _details(item, files)
    if item["files"]:
        yield "\n".join(_file_line(files[k], prefix) for k in sorted(item["files"]))


def render(dest: Path, tag: str, files: dict, items: list, *, repo: str | None = None) -> dict:
    """Write only to a fresh directory. Source volumes can belong to older releases."""
    dest = _local(dest)
    _safe_name(tag)
    prefix = "../.."
    if repo is not None:
        if len(repo.split("/")) != 2:
            raise ValueError("仓库名应为 owner/repo")
        for part in repo.split("/"):
            _safe_name(part)
        prefix = f"https://github.com/{repo}/releases/download"

    groups = defaultdict(list)
    parents = defaultdict(list)
    remaining = set(files)
    for key, row in files.items():
        _check_key(key, row)
    for item in items:
        _check_item(item, files)
        platform, target, kind, _ = _identifier(item)
        remaining.difference_update(item["files"])
        for link in item.get("links", []):
            parents[platform, target, link["kind"], str(link["id"])].append(_identifier(item))
        date = item.get("date") or ""
        year = date[:4] if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date) else "unknown"
        groups[platform, year, kind].append(item)
    for key in sorted(remaining):
        row = files[key]
        groups[row["platform"], "unknown", "other"].append(dict(
            platform=row["platform"], target_id=row["target_id"], kind="other",
            id=row["path"], title="未归组文件", files=[key]))

    pages = {}
    batches = []
    home = [f"# 未明子资料目录 · {tag}", f"共 {len(items):,} 个对象，{len(files):,} 个文件。",
            "按平台、年份和栏目浏览。日期不明的资料单列。未见某项仅表示本版没有对应文件。",
            "下载链接指向整卷，卷名之前是来源版本。按需取回请使用恢复工具。"
            "跨卷文件须取齐各段，按原文件偏移顺序拼接并核对清单摘要。"]
    previous = None
    for (platform, year, kind), group in sorted(groups.items()):
        section = f"{_PLATFORMS[platform]} · " + ("日期不明" if year == "unknown" else year)
        if section != previous:
            home.append(f"## {section}")
            previous = section
        group.sort(key=lambda i: (i.get("date") or "", str(i["id"])))
        links = []
        for start in range(0, len(group), _PAGE_SIZE):
            batch = group[start:start + _PAGE_SIZE]
            filename = f"{year}-{kind}-{1 + start // _PAGE_SIZE}.md"
            for number, item in enumerate(batch, 1):
                uid = _identifier(item)
                if uid in pages:
                    raise ValueError("重复的目录对象")
                pages[uid] = f"{filename}#entry-{number}"
            first, last = batch[0], batch[-1]
            if year != "unknown":
                span = first["date"][5:] + " 至 " + last["date"][5:]
            else:
                span = f"{start + 1}–{start + len(batch)}"
            links.append(f"[{span}]({platform}/{filename})")
            nav = ["[目录首页](../README.md)"]
            if start:
                nav.append(f"[上一页]({year}-{kind}-{start // _PAGE_SIZE}.md)")
            if start + len(batch) < len(group):
                nav.append(f"[下一页]({year}-{kind}-{2 + start // _PAGE_SIZE}.md)")
            batches.append((platform, filename, section, kind, batch, " · ".join(nav)))
        home.append(f"**{_COLUMNS[kind]}**（{len(group)}） " + " · ".join(links))
    if parents.keys() - pages.keys():
        raise ValueError("目录对象关联缺失")

    dest.mkdir(parents=True, exist_ok=False)
    for platform, filename, section, kind, batch, nav in batches:
        folder = dest / platform
        folder.mkdir(exist_ok=True)
        blocks = [f"# {section} · {_COLUMNS[kind]}", f"{nav} · {tag}"]
        for number, item in enumerate(batch, 1):
            blocks.extend(_entry(item, f"entry-{number}", pages, parents, files, prefix))
        blocks.append(nav)
        (folder / filename).write_text("\n\n".join(blocks) + "\n", encoding="utf-8", newline="\n")
    (dest / "README.md").write_text("\n\n".join(home) + "\n", encoding="utf-8", newline="\n")
    return dict(tag=tag, pages=len(batches) + 1, items=len(items), files=len(files), ungrouped=len(remaining))


def _get(obj, *keys):
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _text(value):
    return value if isinstance(value, str) else ""


def _id(value):
    if type(value) not in (str, int) or not str(value).strip():
        raise ValueError("缺少有效的对象标识")
    return str(value)


def _join(*values):
    return "\n".join(v for v in values if _text(v))


def _subtitles(content):
    lines = []
    timed = False
    for block in re.split(r"\n[ \t]*\n", content.replace("\r\n", "\n").replace("\r", "\n")):
        cues = block.strip().splitlines()
        if not cues or cues[0].split()[0] in ("WEBVTT", "NOTE", "STYLE", "REGION"):
            continue
        for number, line in enumerate(cues[:2]):
            if re.match(r"(?:\d+:)?\d{1,2}:\d{2}[.,]\d+\s*-->\s*(?:\d+:)?\d{1,2}:\d{2}[.,]\d+(?:\s|$)", line):
                timed = True
                for raw in cues[number + 1:]:
                    plain = html.unescape(re.sub(r"<[^>]*>", "", raw)).strip()
                    if plain and (not lines or lines[-1] != plain):
                        lines.append(plain)
                break
    if not timed:
        raise ValueError("没有可识别的字幕时间轴")
    return "\n".join(lines)


def _dynamic(obj):
    def description(desc):
        return _text(_get(desc, "text")) or "".join(
            _text(_get(n, "text")) or _text(_get(n, "orig_text"))
            for n in _get(desc, "rich_text_nodes") or [])

    for source in (obj, obj.get("orig")):
        content = _get(source, "modules", "module_dynamic")
        major = _get(content, "major")
        yield _get(content, "topic", "name")
        yield description(_get(content, "desc"))
        yield _get(major, "opus", "title")
        yield description(_get(major, "opus", "summary"))
        for name in ("archive", "article", "common", "music", "live"):
            yield _get(major, name, "title")
            yield _get(major, name, "desc")
        yield _get(content, "additional", "ugc", "title")
        live = _get(major, "live_rcmd", "content")
        if isinstance(live, str):
            try:
                live = json.loads(live)
            except ValueError:
                continue
        yield _get(live, "live_play_info", "title")
        yield _get(live, "live_record_info", "title")


class _PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.ignore = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.ignore = True
        if tag in ("p", "div", "br", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.ignore = False

    def handle_data(self, data):
        if not self.ignore:
            self.parts.append(data)


def _nodes(nodes):
    return "".join(
        _text(_get(n, "word", "words")) or _text(_get(n, "rich", "text"))
        or _text(_get(n, "rich", "orig_text")) or _text(_get(n, "formula", "latex_content"))
        or _text(_get(n, "emoji", "text")) for n in nodes or [])


def _opus(opus):
    paragraphs = _get(opus, "content", "paragraphs")
    if not paragraphs:
        modules = _get(opus, "item", "modules") or _get(opus, "modules") or []
        paragraphs = [p for m in modules for p in _get(m, "module_content", "paragraphs") or []]
    for para in paragraphs:
        yield _nodes(_get(para, "text", "nodes"))
        for item in _get(para, "list", "items") or []:
            yield _nodes(_get(item, "nodes"))
        yield _get(para, "code", "content")
        yield _get(para, "link_card", "card", "title")


def _article(obj):
    for opus in (obj.get("opus_detail"), _get(obj, "view", "opus")):
        text = _join(*_opus(opus))
        if text.strip():
            return text
    for raw in (obj.get("html_text"), _get(obj, "view", "content"), _get(obj, "opus_detail", "h5_content")):
        if _text(raw):
            parser = _PlainHTML()
            parser.feed(raw)
            parser.close()
            text = "".join(parser.parts).strip()
            if text:
                return text
    return _text(_get(obj, "meta", "summary"))


def _article_text(markdown, structured):
    # Keep local edits and the Opus paragraphs an older renderer may have omitted.
    plain = re.sub(r"!?\[([^\]\n]*)\]\([^\n)]*\)", r"\1", markdown)
    plain = re.sub(r"(?m)^[ \t]*[#>*-]+[ \t]+", "", plain).strip()
    return _join(plain, *(line for line in structured.splitlines() if line not in plain))


def _bili_comments(obj):
    section = _id(obj["type"]) + ":" + _id(obj["oid"])
    comments = {}

    def collect(comment, group, root="", parent=""):
        cid = _id(comment.get("rpid_str") or comment.get("rpid"))
        message = _text(_get(comment, "content", "message"))
        direct = str(comment.get("parent_str") or comment.get("parent") or parent)
        if direct == "0":
            direct = parent
        row = comments.setdefault(cid, dict(id=section, comment_id=cid, root_id=root or cid,
                                            parent_id=direct, body=message, groups=[]))
        if group not in row["groups"]:
            row["groups"].append(group)
        for reply in comment.get("replies") or []:
            collect(reply, group, root or cid, cid)

    for group in ("pinned", "up_replied", "top"):
        for comment in obj.get(group) or []:
            collect(comment, group)
    yield from comments.values()


def _youtube_comments(obj):
    video = _id(obj["id"])
    comments = {_id(c["id"]): c for c in obj["comments"]}
    roots = {}
    for cid, comment in comments.items():
        current = cid
        chain = set()
        while current not in roots:
            if current in chain or current not in comments:
                raise ValueError("评论回复链有环或缺少父项")
            chain.add(current)
            parent = _id(comments[current]["parent"])
            if parent == "root":
                break
            current = parent
        root = roots.get(current, current)
        for child in chain:
            roots[child] = root
        yield dict(id=video, comment_id=cid, root_id=root, parent_id=comment["parent"],
                   body=_text(comment.get("text")))


def _kind(row):
    path, role = row["path"].lower(), row["role"]
    if role == "subtitle" and path.endswith((".srt", ".vtt")):
        return "subtitle"
    if path.endswith(".info.json") and role == "metadata":
        return "video"
    if re.fullmatch(r"audio/(au\d+)/\1\.json", path):
        return "audio"
    if path.endswith(".json"):
        if role == "comment":
            return "youtube_comment" if row["platform"] == "youtube" else "comment"
        if role in ("dynamic", "article", "community"):
            return role
        if role == "metadata":
            return {"dynamic.json": "dynamic", "article.json": "article",
                    "post.json": "community"}.get(path.split("/")[-1])
    return None


def _documents(kind, content, owner, key):
    if kind == "subtitle":
        body = _subtitles(content)
        yield dict(id=owner.get("id") or key, body=body)
        return

    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError("检索来源应为 JSON 对象")
    if kind == "video":
        if data.get("_type") in ("playlist", "multi_video"):
            return
        yield dict(id=_id(data.get("id") or data.get("display_id")),
                   title=_text(data.get("title") or data.get("fulltitle")),
                   body=_text(data.get("description")))
    elif kind == "dynamic":
        yield dict(id=_id(data["id_str"]), body=_join(*_dynamic(data)))
    elif kind == "article":
        yield dict(id="cv" + _id(data["cv_id"]), title=_text(_get(data, "meta", "title")),
                   body=_article(data))
    elif kind == "audio":
        yield dict(id="au" + _id(data["id"]), title=_text(data.get("title")),
                   body=_text(data.get("intro")))
    elif kind == "community":
        body = _text(data.get("text")) or "".join(_text(_get(r, "text")) for r in data.get("runs") or [])
        yield dict(id=_id(data["id"]), body=body)
    elif kind == "comment":
        yield from _bili_comments(data)
    elif kind == "youtube_comment":
        yield from _youtube_comments(data)


def _verified(downloads, key, row):
    try:
        path = _local(downloads / key)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != row["size"]:
            raise ValueError(f"检索文件类型或长度不符 {key}")
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    if len(raw) != row["size"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
        raise ValueError(f"检索文件摘要不符 {key}")
    return raw.decode("utf-8-sig")


def _build(db, downloads, tag, files, items):
    db.executescript("""
        CREATE TABLE snapshot (report TEXT NOT NULL);
        CREATE VIRTUAL TABLE search_fts USING fts5(
            kind UNINDEXED, info UNINDEXED, title, body, tokenize='trigram'
        );
    """)
    for key, row in files.items():
        _check_key(key, row)
    owners = {}
    for item in items:
        _check_item(item, files)
        for key in item["files"]:
            if item["kind"] == "video" or key not in owners:
                owners[key] = item

    counts = dict.fromkeys(_KINDS, 0)
    scope = {kind: dict(expected=0, verified=0, missing=0) for kind in _KINDS}
    missing = []
    empty_subtitles = []
    seen = set()
    skipped = 0

    def read(key, kind):
        stats = scope[kind]
        stats["expected"] += 1
        content = _verified(downloads, key, files[key])
        if content is None:
            stats["missing"] += 1
            if len(missing) < 20:
                missing.append(key)
        else:
            stats["verified"] += 1
        return content

    for key in sorted(files):
        row = files[key]
        kind = _kind(row)
        owner = owners.get(key, {})
        if not kind or (kind == "video" and owner.get("kind") == "work"):
            continue
        content = read(key, kind)
        if content is None:
            continue
        for doc in _documents(kind, content, owner, key):
            object_id = str(doc["id"])
            unique = (row["platform"], kind, key if kind == "subtitle" else object_id,
                      doc.get("comment_id", ""))
            if unique in seen:
                skipped += 1
                continue
            seen.add(unique)
            title = doc.pop("title", "")
            body = doc.pop("body")
            if kind == "subtitle" and not body:
                # Preserve a real, verified cue sheet with no words. Never index its
                # cue numbers, timestamps or a fabricated replacement as dialogue.
                empty_subtitles.append(key)
            if kind == "article":
                companion = key.removesuffix(".json") + ".md"
                if companion in files:
                    markdown = read(companion, kind)
                    if markdown:
                        body = _article_text(markdown, body)
                        doc["markdown_key"] = companion
            doc.update(platform=row["platform"], target_id=row["target_id"], key=key,
                       path=row["path"], language=row.get("language", ""), url=_source(owner),
                       title=title or _text(owner.get("title")), date=owner.get("date") or "")
            if owner:
                doc.update(object_kind=owner["kind"], object_id=str(owner["id"]))
            db.execute("INSERT INTO search_fts VALUES (?,?,?,?)",
                       (kind, json.dumps(doc, ensure_ascii=False), title, body))
            counts[kind] += 1

    expected = sum(s["expected"] for s in scope.values())
    verified = sum(s["verified"] for s in scope.values())
    coverage = dict(expected=expected, verified=verified, missing=expected - verified,
                    complete=expected == verified, by_kind=scope, missing_examples=missing,
                    empty_subtitles=empty_subtitles)
    if expected != verified:
        coverage["warning"] = f"有 {expected - verified} 份检索来源未下载，结果只覆盖建库时已核实的文件。"
    report = dict(tag=tag, counts=counts, rows=sum(counts.values()), coverage=coverage,
                  duplicates=skipped)
    db.execute("INSERT INTO snapshot VALUES (?)", (json.dumps(report, ensure_ascii=False),))
    db.commit()
    return report


def index(db_path: Path, downloads: Path, tag: str, files: dict, items: list) -> dict:
    """Build a fresh index. Coverage refers only to searchable sources, never media."""
    _safe_name(tag)
    downloads, db_path = _local(downloads), _local(db_path)
    if downloads == db_path or downloads in db_path.parents:
        raise ValueError("索引必须位于下载树之外")
    if db_path.exists():
        raise FileExistsError("请使用新的索引路径")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Install only a closed database. Never replace a concurrent writer's file.
    with tempfile.TemporaryDirectory(dir=db_path.parent) as directory:
        staging = Path(directory) / "search.sqlite"
        with closing(sqlite3.connect(staging)) as db:
            report = _build(db, downloads, tag, files, items)
        if os.name == "nt":
            os.rename(staging, db_path)
        else:
            os.link(staging, db_path)
    return report


def _excerpt(title, body, query):
    for text in (title, body):
        pos = text.lower().find(query.lower())
        if pos >= 0:
            start, end = max(0, pos - 40), pos + len(query) + 60
            return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    return (title or body)[:100]


def search(db_path: Path, query: str, *, kinds=(), limit=20) -> dict:
    """Literal queries. One/two-character searches scan the selected categories."""
    if not isinstance(query, str) or not query.strip() or "\x00" in query:
        raise ValueError("请输入非空检索词")
    kinds = (kinds,) if isinstance(kinds, str) else tuple(kinds)
    if not set(kinds).issubset(_KINDS) or type(limit) is not int or limit < 1:
        raise ValueError("无效的检索类型或数量")
    path = _local(db_path)
    if not path.is_file():
        raise FileNotFoundError("本地检索索引不存在")
    sql = "SELECT kind, info, title, body FROM search_fts WHERE "
    if len(query) < 3:
        sql += "(instr(lower(title), lower(?)) OR instr(lower(body), lower(?)))"
        params = [query, query]
        order = "rowid"
    else:
        sql += "search_fts MATCH ?"
        params = ['"' + query.replace('"', '""') + '"']
        order = "rank, rowid"
    if kinds:
        sql += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
        params.extend(kinds)
    sql += f" ORDER BY {order} LIMIT ?"
    params.append(limit)

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        report = json.loads(db.execute("SELECT report FROM snapshot").fetchone()[0])
        hits = []
        for kind, info, title, body in db.execute(sql, params):
            hit = json.loads(info)
            hit.update(kind=kind, tag=report["tag"], snippet=_excerpt(title, body, query))
            hits.append(hit)
    return dict(**report, hits=hits)
