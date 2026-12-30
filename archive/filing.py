"""Physical filing rules for one biliyt delivery. Never edit source content."""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import PurePosixPath
import re

TARGETS = {"bilibili": "bili_23191782", "youtube": "yt_wujixuanshi"}
NAMES = dict(video="视频", dynamic="动态", article="专栏", music="音乐", community="社区帖",
             favorite="收藏夹", profile="主页", comments="独立评论", attachments="共用附件",
             other="未归组")
VIDEO = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".avi", ".m4v"}
AUDIO = {".m4a", ".mp3", ".opus", ".ogg", ".mka", ".wav", ".flac", ".aac"}
IMAGES = {".jpg", ".jpeg", ".avif", ".png", ".gif", ".webp", ".mpo"}
CAPTIONS = {".srt", ".vtt", ".ass", ".lrc", ".ttml", ".srv1", ".srv2", ".srv3", ".json3"}
MEDIA_ROLES = {"video", "audio", "music"}
BV = re.compile(r"(BV[0-9A-Za-z]+)(?:_p([0-9]+))?")
TOKEN = re.compile(r"[0-9A-Za-z_-]{1,128}")
LANG = re.compile(r"[a-zA-Z]{2,8}(?:[-_][a-zA-Z0-9]+)*")
ZONE = timezone(timedelta(hours=8))


def timestamp(value):
    try:
        second = int(value)
        if second > 0:
            return datetime.fromtimestamp(second, ZONE).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    return ""


def mapping(obj):
    return obj if isinstance(obj, dict) else {}


def identifier(value):
    if type(value) in (int, str) and TOKEN.fullmatch(str(value)):
        return str(value)
    return ""


def title(value):
    if not isinstance(value, str) or re.search(r"[\ud800-\udfff]", value):
        return ""
    return value.strip()


def token(path):
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:20]


@dataclass(frozen=True)
class Entry:
    kind: str
    code: str
    role: str
    part: str = ""
    language: str = ""
    name: str = ""
    published: str = ""
    aid: str = ""
    inside: str = ""
    warning: str = ""

    def relative(self, platform, target, filename):
        # Paths are validated again by the storage boundary.
        sub = self.inside or filename
        return "/".join(x for x in ("馆藏", platform, target, NAMES[self.kind], self.code,
                                    self.part, sub) if x)


def _media(platform, stem, data, role):
    leaf = stem.rsplit("/", 1)[-1]
    match = re.search(r"\[([A-Za-z0-9_-]+)\]$", leaf)
    fallback = match[1] if match else leaf
    vid = identifier(data.get("id")) or identifier(data.get("display_id"))
    if platform == "bilibili":
        vid = vid or identifier(data.get("bvid"))
        bv = BV.fullmatch(vid or fallback)
        if not bv:
            return None
        code, part = bv.groups()
        part = "P" + part if part else ""
        aid = identifier(data.get("aid"))
        if not aid:
            old = data.get("_old_archive_ids")
            for item in old if isinstance(old, list) else []:
                found = re.fullmatch(r"bilibili ([0-9]+)(?:_part[0-9]+)?", str(item))
                if found:
                    aid = found[1]
                    break
    else:
        code, part, aid = vid or fallback, "", ""
        if not identifier(code) or (not vid and len(code) != 11):
            return None
    if match and vid and match[1] != vid:
        return None
    date = ""
    try:
        date = datetime.strptime(str(data.get("upload_date")), "%Y%m%d").date().isoformat()
    except ValueError:
        pass
    name = (title(data.get("playlist_title")) if part else title(data.get("title")))
    return Entry("video", code, role, part, name=name, published=date, aid=aid)


def group(rel, known):
    """Prefer an exact dotted stem to guessing the last component is a language."""
    for suffix, role in ((".info.json", "metadata"), (".danmaku.xml", "danmaku"),
                         (".comments.json", "comment"), (".comments.md", "comment")):
        if rel.endswith(suffix):
            return rel[:-len(suffix)], role, ""
    path = PurePosixPath(rel)
    ext = path.suffix.lower()
    stem = str(path.with_suffix(""))
    if ext in CAPTIONS:
        prefix, _, lang = stem.rpartition(".")
        if prefix and LANG.fullmatch(lang) and not known(stem + ".info.json"):
            return prefix, "subtitle", lang
        return stem, "subtitle", ""
    if ext in VIDEO:
        return stem, "video", ""
    if ext in AUDIO:
        return stem, "audio", ""
    if ext in IMAGES:
        return stem, "thumbnail", ""
    return stem, "other", ""


def _independent_comment(filename, rt, oid, data, aid_owner):
    """A discussion number can belong to a post that shares a video or song."""
    separate = Entry("comments", f"{rt}-{oid}", "comment")
    if any(data.get(k) is not None and str(data[k]) != expected
           for k, expected in (("type", rt), ("oid", oid))):
        return replace(separate, warning="comment_key_mismatch")
    kind = title(data.get("carrier_kind"))
    url = title(data.get("source_url"))
    inside = "评论/" + filename
    patterns = {
        "dynamic": r"t\.bilibili\.com/([0-9]+)",
        "video": r"www\.bilibili\.com/video/(BV[0-9A-Za-z]+)",
        "article": r"www\.bilibili\.com/read/(cv[0-9]+)",
    }
    if kind in patterns:
        match = re.fullmatch(r"https?://" + patterns[kind] + r"/?(?:[?#].*)?", url)
        if match:
            return Entry(kind, match[1], "comment", inside=inside)
    if rt == "1" and kind in ("", "video"):
        code = aid_owner(oid)
        if code:
            return Entry("video", code, "comment", inside=inside)
    if rt == "14" and oid.isdigit() and not kind:
        return Entry("music", "au" + oid, "comment", inside=inside)
    return separate


def classify(platform, rel, lookup, aid_owner):
    """Only read descriptive fields and direct ownership. Keep unknown bytes."""
    path = PurePosixPath(rel)
    head, _, tail = rel.partition("/")
    ext = path.suffix.lower()
    if rel.endswith(".info.json"):
        d = lookup(rel)
        playlist = d.get("_type") in ("playlist", "multi_video")
        entry = _media(platform, rel[:-10], d, "playlist" if playlist else "metadata")
        if entry:
            return entry
        return Entry("other", token(rel), "metadata", warning="unresolved_metadata")
    if platform == "bilibili":
        if head in ("comment_images", "card_images"):
            role = "registry" if ext in (".json", ".jsonl") else "image" if ext in IMAGES else "evidence"
            return Entry("attachments", head, role, inside=tail)
        if head == "audio":
            au, _, sub = tail.partition("/")
            if re.fullmatch("au[0-9]+", au) and sub:
                role = ("music" if ext in AUDIO | VIDEO else "thumbnail" if ext in IMAGES
                        else "subtitle" if ext in CAPTIONS else "metadata")
                d = lookup("audio/" + au + "/" + au + ".json")
                return Entry("music", au, role, name=title(d.get("title")), inside=sub)
            if tail == "registry.json":
                return Entry("attachments", "audio", "registry")
        if head == "profile" and (tail in ("profile.json", "profile.md", "collections.json")
                                  or tail.startswith(("assets/", "snapshots/"))):
            return Entry("profile", "bili_23191782", "image" if ext in IMAGES else "profile", inside=tail)
        if head == "favorites":
            match = re.fullmatch(r"fav_([0-9]+)_.*\.(json|md)", tail)
            if match or tail == "index.md":
                return Entry("favorite", match[1] if match else "index", "favorite")
        if head in ("dynamics", "articles"):
            directory, _, sub = tail.partition("/")
            kind = "dynamic" if head == "dynamics" else "article"
            if sub in (kind + ".json", kind + ".md", "comments.json", "comments.md") or sub.startswith("images/"):
                d = lookup(f"{head}/{directory}/{kind}.json")
                if kind == "dynamic":
                    modules = mapping(d.get("modules"))
                    author = mapping(modules.get("module_author"))
                    major = mapping(mapping(modules.get("module_dynamic")).get("major"))
                    name = title(mapping(major.get("opus")).get("title"))
                    code, date = identifier(d.get("id_str")), timestamp(author.get("pub_ts"))
                else:
                    meta = mapping(d.get("meta"))
                    name = title(meta.get("title"))
                    code, date = identifier(d.get("cv_id")), timestamp(meta.get("publish_time"))
                    if code:
                        code = "cv" + code
                role = "comment" if sub.startswith("comments.") else "image" if sub.startswith("images/") else kind
                return Entry(kind, code or token(directory), role, name=name, published=date, inside=sub,
                             warning="" if code else "missing_id")
        match = re.fullmatch(r"comments/([0-9]+)-([a-zA-Z0-9_-]+)\.(json|md)", rel)
        if match:
            rt, oid, _ = match.groups()
            data = lookup(f"comments/{rt}-{oid}.json")
            return _independent_comment(tail, rt, oid, data, aid_owner)
    else:
        match = re.fullmatch(r"comments/(status/)?([a-zA-Z0-9_-]+)\.(json|md)", rel)
        if match:
            return Entry("video", match[2], "comment_status" if match[1] else "comment",
                         inside="评论/" + tail)
        if head == "community":
            code, _, sub = tail.partition("/")
            if identifier(code) and (sub in ("post.json", "post.md") or sub.startswith("images/")):
                return Entry("community", code, "image" if sub.startswith("images/") else "community",
                             inside=sub)
    stem, role, lang = group(rel, lookup.exists)
    if role != "other":
        data = lookup(stem + ".info.json")
        item = _media(platform, stem, data, role)
        if item:
            return replace(item, language=lang)
    return Entry("other", token(rel), role, language=lang, warning="unassigned")


class Metadata:
    """One target per cache. An absent or malformed source never becomes a fake file."""
    def __init__(self, resolve):
        self.resolve = resolve
        self.cache = {}
        self.invalid = set()

    def exists(self, rel):
        return self.resolve(rel) is not None

    def __call__(self, rel):
        if rel not in self.cache:
            path = self.resolve(rel)
            obj = {}
            if isinstance(path, dict):
                obj = path
            elif path:
                try:
                    with path.open("r", encoding="utf-8-sig") as src:
                        raw = json.load(src)
                    if not isinstance(raw, dict):
                        raise ValueError("metadata is not an object")
                    # Retain only fields used to file this group. No unbounded media manifests.
                    obj = {k: raw[k] for k in ("id", "display_id", "bvid", "aid", "title", "playlist_title",
                           "upload_date", "_type", "_old_archive_ids", "id_str", "cv_id",
                           "carrier_kind", "source_url", "type", "oid") if k in raw}
                    if "meta" in raw:
                        meta = mapping(raw["meta"])
                        obj["meta"] = {k: meta[k] for k in ("title", "publish_time") if k in meta}
                    if "modules" in raw:
                        mods = mapping(raw["modules"])
                        major = mapping(mapping(mods.get("module_dynamic")).get("major"))
                        obj["modules"] = dict(module_author=dict(pub_ts=mapping(mods.get("module_author")).get("pub_ts")),
                                              module_dynamic=dict(major=dict(opus=dict(title=mapping(major.get("opus")).get("title")))))
                except (ValueError, UnicodeError, RecursionError):
                    self.invalid.add(rel)
            self.cache[rel] = obj
        return self.cache[rel]
