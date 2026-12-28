"""Build the public object index from admitted download keys and local text only."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.parse import unquote

BILI = "bilibili/bili_23191782/"
YT = "youtube/yt_wujixuanshi/"
_VIDEO = set("mp4 mkv webm flv mov avi m4v".split())
_AUDIO = set("m4a mp3 opus ogg mka wav flac aac".split())
_IMAGE = set("jpg jpeg png webp gif avif mpo".split())
_SUB = set("srt vtt ass lrc ttml srv1 srv2 srv3 json3".split())
_BV = re.compile(r"(BV[0-9a-zA-Z]{1,128})(?:_p([0-9]{1,10}))?")
_HEX = re.compile("[0-9a-f]{64}")
_SCOPES = ("comment_images", "card_images")
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_UNSAFE = re.compile(
    r"(?i)(?://|[a-z]:[\\/]|\\\\|/(?:opt|home|users|tmp)/|localhost|modal\.run|"
    r"cookie|bearer|authorization|password|token|secret|signature|[?&][^\s]*=|"
    r"(?<!\w)(?:sig|key|expires|auth|access_key|wssecret)\s*=|<[^>]*>|"
    r"[\x00-\x1f\x7f\ud800-\udfff])"
)


def _safe_path(path):
    return (isinstance(path, str) and not re.search(r"[\\:\x00-\x1f]", path)
            and all(p not in {"", ".", ".."} for p in path.split("/")))


def _subtitle(stem):
    name, _, lang = stem.rpartition(".")
    if name and re.fullmatch(r"[A-Za-z]{2,8}(?:[-_][a-zA-Z0-9]+)*", lang):
        return name, lang
    return stem, ""


def classify(key: str) -> tuple[str, str]:
    """Lexical role. The exact info basename can disambiguate a subtitle later."""
    if not key.startswith((BILI, YT)) or not _safe_path(key):
        return "other", ""
    bili = key.startswith(BILI)
    path = key.split("/", 2)[2]
    head, _, tail = path.partition("/")
    stem, _, ext = path.rpartition(".")
    ext = ext.lower()
    if path.endswith(".info.json"):
        return "metadata", ""
    if bili:
        if head in _SCOPES:
            if tail in {"links.json", "images.jsonl", "unavailable.json"}:
                return "registry", ""
            if tail.startswith("objects/") and ext in _IMAGE:
                return "image", ""
            if tail.startswith(("checks/", "previews/", "evidence/")):
                return "evidence", ""
            return "other", ""
        if path == "audio/registry.json":
            return "registry", ""
        if re.fullmatch(r"audio/(au[0-9]+)/\1\.json", path):
            return "metadata", ""
        if re.fullmatch(r"audio/(au[0-9]+)/\1\.\w+", path) and ext in _AUDIO | {"mp4", "webm"}:
            return "music", ""
        if re.fullmatch(r"audio/au[0-9]+/cover\.\w+", path) and ext in _IMAGE:
            return "thumbnail", ""
        if re.fullmatch(r"audio/au[0-9]+/lyrics\.lrc", path):
            return "subtitle", ""
        if path in {"profile/profile.json", "profile/profile.md"}:
            return "profile", ""
        if path == "profile/collections.json":
            return "collection", ""
        if path == "favorites/index.md" or re.fullmatch(r"favorites/fav_[0-9]+_[^/]+\.(json|md)", path):
            return "favorite", ""
        if re.fullmatch(r"dynamics/[^/]+/dynamic\.(json|md)", path):
            return "dynamic", ""
        if re.fullmatch(r"articles/[^/]+/article\.(json|md)", path):
            return "article", ""
        if re.match(r"(?:profile/assets|(?:articles|dynamics)/[^/]+/images)/", path):
            return ("image" if ext in _IMAGE else "other"), ""
        if (path.endswith((".comments.json", ".comments.md"))
                or re.fullmatch(r"(?:comments/[0-9]+-[^/]+|(?:articles|dynamics)/[^/]+/comments)\.(json|md)", path)):
            return "comment", ""
    else:
        if re.fullmatch(r"comments/status/[^/]+\.json", path):
            return "comment_status", ""
        if re.fullmatch(r"comments/[^/]+\.(json|md)", path):
            return "comment", ""
        if re.fullmatch(r"community/[^/]+/post\.(json|md)", path):
            return "community", ""
        if re.match(r"community/[^/]+/images/", path):
            return ("image" if ext in _IMAGE else "other"), ""
    if path.endswith(".danmaku.xml"):
        return "danmaku", ""
    if ext in _SUB:
        return "subtitle", _subtitle(stem)[1]
    for role, extensions in (("video", _VIDEO), ("audio", _AUDIO), ("thumbnail", _IMAGE)):
        if ext in extensions:
            return role, ""
    return "other", ""


def _aid(bv):
    """Decode the 9 permuted base58 digits, including the high marker bit."""
    alphabet = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"
    if len(bv) != 12 or not bv.startswith("BV1"):
        return ""
    number = 0
    for i in (9, 7, 5, 6, 4, 8, 3, 10, 11):
        digit = alphabet.find(bv[i])
        if digit < 0:
            return ""
        number = number * 58 + digit
    if number >> 51 != 1:
        return ""
    return str((number & ((1 << 51) - 1)) ^ 23442827791579)


def _id(value):
    value = str(value) if type(value) is int else value
    return value if isinstance(value, str) and _ID.fullmatch(value) else ""


def _yt_comment_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,256}", value) else ""


def _title(value, fallback):
    return value.strip()[:512] if isinstance(value, str) and value.strip() and not _UNSAFE.search(value) else fallback


def _date(value):
    try:
        if type(value) in (int, float) and value > 0:
            d = datetime.fromtimestamp(value, timezone(timedelta(hours=8)))
        else:
            d = datetime.strptime(str(value), "%Y%m%d")
        return d.date().isoformat()
    except (ValueError, OSError, OverflowError):
        return ""


def _obj(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _section(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", value):
        return value
    return ""


def _sha(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _comment_reference(url):
    # The comment body may carry an earlier http version of a CDN URL.
    # Compare only that reference with the ledger. The ledger key and its
    # actual source digest remain byte-for-byte as delivered.
    if re.match(r"^(?:http:)?//(?:i[0-9]+\.hdslb\.com|album\.biliimg\.com)/", url, re.I):
        return "https:" + url[url.index("//"):]
    return url


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


class _Index:
    def __init__(self, files, sources):
        self.files = files
        self.sources = sources
        self.items = {}
        self.issues = set()
        self.roles = defaultdict(list)
        self.dirs = defaultdict(list)
        self.sections = {}
        self.parents = defaultdict(dict)
        self.pictures = {}
        self.picture_counts = {}
        self.channels = {}
        self.used = set()
        self.audio = defaultdict(list)
        for key in sorted(files):
            if not key.startswith((BILI, YT)) or not _safe_path(key):
                self.issue(key, "invalid_key")
                continue
            role, _ = classify(key)
            self.roles[role].append(key)
            self.dirs[key.rsplit("/", 1)[0]].append(key)

    def issue(self, key, code, blocking=True):
        self.issues.add((key, code, blocking))

    def read(self, key, expected=dict):
        try:
            with self.sources[key].open("r", encoding="utf-8-sig") as stream:
                data = json.load(stream, object_pairs_hook=_unique)
            if isinstance(data, expected):
                return data
        except (OSError, ValueError, KeyError, RecursionError):
            pass
        self.issue(key, "invalid_json")
        return expected()

    def item(self, prefix, kind, ident, title=None, date="", url=""):
        platform, target, _ = prefix.split("/")
        item = self.items.setdefault((prefix, kind, ident), dict(
            platform=platform, target_id=target, kind=kind, id=ident,
            title=ident, date="", url="", files=set(), links={}, meta={}))
        if item["title"] == ident:
            item["title"] = _title(title, ident)
        item["date"] = item["date"] or date
        item["url"] = item["url"] or url
        return item

    def attach(self, item, *keys):
        for key in keys:
            if key in self.files:
                item["files"].add(key)
                self.used.add(key)

    def link(self, item, child):
        item["links"][child["kind"], child["id"]] = None

    def checked(self, key, root, row, size_field="size"):
        """Resolve a registered relative path only inside the admitted table."""
        path = row.get("path")
        digest = row.get("sha256")
        size = row.get(size_field)
        if (not _safe_path(path) or not isinstance(digest, str) or not _HEX.fullmatch(digest)
                or type(size) is not int or size < 0):
            self.issue(key, "invalid_asset_record")
            return None
        target = root + path
        file = self.files.get(target)
        if file is None:
            self.issue(key, "asset_missing", False)
        elif file["size"] != size or (file.get("sha256") and file["sha256"] != digest):
            self.issue(key, "asset_mismatch")
        else:
            return target
        return None

    def media(self):
        groups = defaultdict(list)
        for role in ("metadata", "video", "audio", "music", "subtitle", "thumbnail", "danmaku"):
            for key in self.roles[role]:
                au = re.fullmatch(BILI + r"audio/(au[0-9]+)/[^/]+", key)
                if au:
                    self.audio[au[1]].append(key)
                    continue
                stem = key.rsplit(".", 1)[0]
                if role in ("metadata", "danmaku"):
                    stem = stem.rsplit(".", 1)[0]
                elif role == "subtitle":
                    if stem + ".info.json" in self.files:
                        self.files[key]["language"] = ""
                    else:
                        stem, self.files[key]["language"] = _subtitle(stem)
                groups[stem].append(key)
        for stem, keys in sorted(groups.items()):
            info = stem + ".info.json"
            data = self.read(info) if info in self.files else {}
            key = info if info in self.files else keys[0]
            name = stem.rsplit("/", 1)[1]
            bracket = re.search(r"\[([a-zA-Z0-9_-]+)\]$", name)
            bili = stem.startswith(BILI)
            fallback = bracket[1] if bracket else ""
            if not fallback and (_BV.fullmatch(name) if bili else re.fullmatch(r"[\w-]{11}", name)):
                fallback = name
            playlist = data.get("_type") in ("playlist", "multi_video")
            ident = _id(data.get("id") or data.get("display_id") or fallback
                        or (data.get("bvid") if playlist else None))
            if not ident or (bili and not _BV.fullmatch(ident)):
                self.issue(key, "media_id_unknown", False)
                continue
            if bracket and ident != fallback and (_BV.fullmatch(fallback) if bili else len(fallback) == 11):
                self.issue(key, "media_id_mismatch")
                continue
            title = data.get("title")
            date = _date(data.get("upload_date"))
            if not bili:
                if not playlist:
                    item = self.item(YT, "video", ident, title, date, "https://www.youtube.com/watch?v=" + ident)
                    self.attach(item, *keys)
                    self.channel(key, item, data.get("channel_id"))
                continue
            bv, part = _BV.fullmatch(ident).groups()
            page = "https://www.bilibili.com/video/" + bv
            aid = _id(data.get("aid"))
            derived = _aid(bv)
            if ((data.get("aid") and (not aid.isdigit() or (derived and aid != derived)))
                    or (data.get("bvid") and data["bvid"] != bv)):
                self.issue(key, "video_identity_mismatch")
                continue
            work = self.item(BILI, "work", bv, date=date, url=page)
            aid = aid or derived or work["meta"].get("aid")
            if aid:
                if work["meta"].get("aid", aid) != aid:
                    self.issue(key, "aid_conflict")
                    continue
                work["meta"]["aid"] = aid
                work["meta"]["comment_key"] = self.sections[stem] = "1:" + aid
            if playlist:
                self.attach(work, *keys)
                work["title"] = _title(title, work["title"])
                work["meta"]["playlist"] = True
                continue
            playlist_id = _id(data.get("playlist_id"))
            playlist_bv = _BV.fullmatch(playlist_id)
            if playlist_bv and playlist_bv[1] != bv:
                self.issue(key, "playlist_id_mismatch")
            if work["title"] == bv:
                work["title"] = _title(data.get("playlist_title") or title, bv)
            item = self.item(BILI, "video", ident, title, date, page + ("?p=" + part if part else ""))
            self.attach(item, *keys)
            self.link(work, item)
            item["meta"]["bvid"] = bv
            if aid:
                item["meta"]["aid"] = aid
            if part:
                item["meta"]["part"] = int(part)

    def channel(self, key, item, value):
        channel = _id(value)
        if channel:
            if self.channels.setdefault(YT, channel) != channel:
                self.issue(key, "channel_mismatch")
            item["meta"]["channel"] = channel
        elif value is not None:
            self.issue(key, "invalid_channel")

    def bili_comments(self, key):
        data = self.read(key)
        section = _section(_id(data.get("type")) + ":" + _id(data.get("oid")))
        direct = re.fullmatch(BILI + r"comments/([0-9]+)-([A-Za-z0-9_-]+)\.json", key)
        stem = key[:-len(".comments.json")] if key.endswith(".comments.json") else key.rsplit("/", 1)[0]
        expected = ":".join(direct.groups()) if direct else self.sections.get(stem)
        if not section or (expected and expected != section):
            self.issue(key, "section_mismatch")
            return
        item = self.item(BILI, "comment", section, data.get("carrier_title"))
        self.attach(item, key, key[:-4] + "md")
        meta = item["meta"]
        comments = self.parents[section]
        snapshots = meta.setdefault("snapshots", [])
        source = len(snapshots)
        snapshot = {"key": key}
        snapshots.append(snapshot)
        when = data.get("fetched_at")
        if isinstance(when, str) and re.fullmatch(r"[0-9Tt Zz.+:-]+", when):
            snapshot["fetched_at"] = when
        if data.get("carrier_kind") in ("article", "video", "dynamic", "audio"):
            snapshot["carrier_kind"] = data["carrier_kind"]
        strategy = _obj(data.get("strategy"))
        snapshot["strategy"] = _numbers(strategy, ("top_n", "include_pinned", "include_up_replies",
                                                  "max_sub_replies_per_root"))
        for group in ("pinned", "up_replied", "top"):
            roots = data.get(group, [])
            if not isinstance(roots, list):
                self.issue(key, "invalid_comment_group")
                continue
            stack = [(r, "", "", i) for i, r in reversed(list(enumerate(roots, 1)))]
            while stack:
                raw, enclosing, root, pos = stack.pop()
                row = _obj(raw)
                rid = _id(row.get("rpid_str") or row.get("rpid"))
                oid = _id(row.get("oid_str") or row.get("oid"))
                kind = _id(row.get("type"))
                if not rid or rid in ("0", "root") or (oid and oid != section.split(":")[1]) or (
                        kind and kind != section.split(":")[0]):
                    self.issue(key, "comment_identity_mismatch")
                    continue
                parent = _id(row.get("parent_str") or row.get("parent"))
                root_id = _id(row.get("root_str") or row.get("root"))
                root = root or rid
                if parent in ("", "0"):
                    parent = enclosing or "root"
                if root_id not in ("", "0", root) or (not enclosing and parent != "root"):
                    self.issue(key, "comment_root_mismatch")
                entry = comments.setdefault(rid, dict(id=rid, parent=parent, root=root,
                                                      position=len(comments) + 1, groups=[], occurrences=[]))
                if (entry["parent"], entry["root"]) != (parent, root):
                    self.issue(key, "comment_parent_conflict")
                if group not in entry["groups"]:
                    entry["groups"].append(group)
                entry["occurrences"].append([source, group, enclosing, pos])
                pictures = _obj(row.get("content")).get("pictures")
                if isinstance(pictures, list):
                    self.picture_counts[section, rid] = len(pictures)
                for n, picture in enumerate(_list(pictures), 1):
                    url = _obj(picture).get("img_src")
                    if isinstance(url, str) and url:
                        try:
                            digest = _sha(_comment_reference(url))
                        except UnicodeError:
                            self.issue(key, "invalid_image_url")
                            continue
                        if self.pictures.setdefault((section, rid, n), digest) != digest:
                            self.issue(key, "comment_picture_conflict")
                if row.get("replies") is not None and not isinstance(row["replies"], list):
                    self.issue(key, "invalid_replies")
                for i, child in reversed(list(enumerate(_list(row.get("replies")), 1))):
                    stack.append((child, rid, root, i))

    def youtube_comments(self, key, status):
        data = self.read(key)
        video = key.rsplit("/", 1)[1][:-5]
        if not video or _id(data.get("id")) != video:
            self.issue(key, "video_id_mismatch")
            return
        item = self.item(YT, "youtube_comment", video, data.get("title"),
                         url="https://www.youtube.com/watch?v=" + video)
        self.attach(item, key)
        self.channel(key, item, data.get("channel"))
        meta = item["meta"]
        at = data.get("at")
        if at is not None:
            if isinstance(at, str) and re.fullmatch(r"[0-9Tt Zz.+:-]+", at):
                meta["status_at" if status else "at"] = at
            else:
                self.issue(key, "invalid_comment_time")
        if status:
            state = data.get("status")
            if state not in ("saved", "empty", "closed", "restricted", "top_unavailable"):
                self.issue(key, "unknown_comment_status")
                return
            meta["status"] = state
            meta.update(_numbers(data, ("partial", "sort_unconfirmed", "capped", "reported")))
            if "comments" not in meta:
                if state in ("saved", "empty"):
                    self.issue(key, "snapshot_missing", False)
            elif meta.get("at") and meta.get("status_at"):
                if meta["at"] != meta["status_at"]:
                    self.issue(key, "different_observation", False)
                elif state != ("saved" if meta["count"] else "empty"):
                    self.issue(key, "comment_status_mismatch")
            return

        self.attach(item, key[:-4] + "md")
        policy = _obj(data.get("policy"))
        meta["policy"] = _numbers(policy, ("pinned", "top_non_pinned", "max_root_scan",
                                           "reply_request_per_thread", "only_available"))
        if policy.get("sort") == "top":
            meta["policy"]["sort"] = "top"
        comments = {}
        if not isinstance(data.get("comments"), list):
            self.issue(key, "invalid_comments")
        for pos, raw in enumerate(_list(data.get("comments")), 1):
            row = _obj(raw)
            rid, parent = _yt_comment_id(row.get("id")), _yt_comment_id(row.get("parent"))
            if not rid or rid == "root" or not parent or rid in comments:
                self.issue(key, "invalid_comment_id")
                continue
            comments[rid] = dict(id=rid, parent=parent, position=pos)
        self.tree(item, key, comments, youtube=True)
        roots = set()
        for group in ("pinned", "top"):
            meta[group] = []
            for value in _list(data.get(group)):
                rid = _yt_comment_id(value)
                if rid in roots or comments.get(rid, {}).get("parent") != "root":
                    self.issue(key, "invalid_root_selection")
                    continue
                roots.add(rid)
                meta[group].append(rid)
        if "pinned" in data and "top" in data and len(roots) != meta["root_count"]:
            self.issue(key, "root_count_mismatch")
        meta.update(_numbers(data, ("received", "scanned_roots", "duplicates", "not_selected",
                                    "replies_at_request_limit")))
        if all(k in meta for k in ("received", "duplicates", "not_selected")):
            if meta["count"] + meta["duplicates"] + meta["not_selected"] != meta["received"]:
                self.issue(key, "received_count_mismatch")
        for field in ("reply_count", "max_depth"):
            if field in data and meta[field] != data[field]:
                self.issue(key, "comment_count_mismatch")

    def tree(self, item, key, comments, youtube=False):
        # Memoize visited chains. Selected Bilibili replies may omit direct parents.
        resolved = {"root": ("", -1)}
        for rid in comments:
            current = rid
            chain = {}
            while current not in resolved:
                if current in chain:
                    self.issue(key, "comment_cycle")
                    break
                if current not in comments:
                    self.issue(key, "comment_parent_missing", youtube)
                    break
                chain[current] = None
                current = comments[current]["parent"]
            root, depth = resolved.get(current, ("", None))
            for child in reversed(chain):
                row = comments[child]
                if depth is not None:
                    root = root or child
                    depth += 1
                    if row.get("root", root) != root:
                        self.issue(key, "comment_root_mismatch")
                    row.update(root=root, depth=depth)
                resolved[child] = root, depth
        roots = sum(row["parent"] == "root" for row in comments.values())
        meta = item["meta"]
        meta.update(comments=list(comments.values()), count=len(comments),
                    root_count=roots, reply_count=len(comments) - roots)
        if youtube:
            meta["max_depth"] = max((r.get("depth", 0) for r in comments.values()), default=0)

    def comments(self):
        for key in self.roles["comment"]:
            if key.endswith(".json"):
                if key.startswith(BILI):
                    self.bili_comments(key)
                else:
                    self.youtube_comments(key, False)
        for section, rows in self.parents.items():
            item = self.items[BILI, "comment", section]
            self.tree(item, item["meta"]["snapshots"][0]["key"], rows)
        for key in self.roles["comment_status"]:
            self.youtube_comments(key, True)

    def link_comments(self):
        for (prefix, kind, ident), item in self.items.items():
            if prefix == YT and kind == "video":
                child = self.items.get((YT, "youtube_comment", ident))
            else:
                child = self.items.get((prefix, "comment", item["meta"].get("comment_key")))
            if child:
                self.link(item, child)

    def community(self, key):
        data = self.read(key)
        post = key.split("/")[-2]
        if not post or _id(data.get("id")) != post:
            self.issue(key, "post_id_mismatch")
            return
        item = self.item(YT, "community", post, url="https://www.youtube.com/post/" + post)
        self.attach(item, key, key[:-4] + "md")
        self.channel(key, item, data.get("channel"))
        meta = item["meta"]
        meta["pictures"] = len(_list(data.get("pictures")))
        meta["images"] = []
        for name in ("published_relative", "observed_at"):
            if data.get(name):
                meta[name] = _title(data[name], "")
        if data.get("attached_kinds"):
            self.issue(key, "community_attachment", False)
        seen = set()
        for value in _list(data.get("images")):
            row = _obj(value)
            pos = row.get("position")
            path = row.get("path")
            if (type(pos) is not int or pos < 1 or pos in seen or not isinstance(path, str)
                    or not re.fullmatch(rf"images/{pos:03d}-[0-9a-f]{{64}}\.\w+", path)
                    or path.split("-", 1)[1].split(".")[0] != row.get("sha256")
                    or (meta["pictures"] and pos > meta["pictures"])):
                self.issue(key, "invalid_community_image")
                continue
            seen.add(pos)
            file = self.checked(key, key[:-9], row)
            if file:
                self.attach(item, file)
                meta["images"].append({"position": pos, "file": file})
        if len(seen) < meta["pictures"]:
            self.issue(key, "community_image_missing", False)

    def music(self):
        registry = BILI + "audio/registry.json"
        entries = {}
        if registry in self.files:
            data = self.read(registry)
            rows = _list(data.get("items"))
            if data.get("total") != len(rows) or not isinstance(data.get("items"), list):
                self.issue(registry, "registry_count_mismatch")
            for raw in rows:
                entry = _obj(raw)
                au = _id(entry.get("id"))
                if not re.fullmatch("au[0-9]+", au) or au in entries:
                    self.issue(registry, "invalid_audio_id")
                    continue
                entries[au] = entry
        for au in sorted(set(self.audio) | set(entries)):
            entry = entries.get(au, {})
            info = BILI + f"audio/{au}/{au}.json"
            data = self.read(info) if info in self.files else {}
            if info in self.files and _id(data.get("id")) != au[2:]:
                self.issue(info, "audio_id_mismatch")
                continue
            item = self.item(BILI, "audio", au, data.get("title") or entry.get("title"),
                             url="https://www.bilibili.com/audio/" + au)
            meta = item["meta"]
            self.attach(item, *self.audio[au])
            meta["registered"] = bool(entry)
            if not entry:
                self.issue(self.audio[au][0], "audio_registry_missing", False)
                continue
            self.attach(item, registry)
            if info in self.files and (not _id(entry.get("owner")) or _id(entry.get("owner")) != _id(data.get("uid"))):
                self.issue(registry, "audio_owner_mismatch")
            section = _section(entry.get("comment_key"))
            if section and section == "14:" + au[2:]:
                meta["comment_key"] = section
            elif entry.get("comment_key"):
                self.issue(registry, "audio_section_mismatch")
            dynamic = _id(entry.get("dynamic"))
            if dynamic:
                meta["dynamic"] = dynamic
                if (BILI, "dynamic", dynamic) not in self.items:
                    self.issue(registry, "audio_dynamic_missing", False)
            elif entry.get("dynamic"):
                self.issue(registry, "invalid_audio_dynamic")
            registered = set()
            if not isinstance(entry.get("files"), dict):
                self.issue(registry, "invalid_audio_registry")
            for path, record in _obj(entry.get("files")).items():
                if not path.startswith(au + "/"):
                    self.issue(registry, "audio_path_mismatch")
                    continue
                target = self.checked(registry, BILI + "audio/", {**_obj(record), "path": path})
                if target:
                    registered.add(target)
                    self.attach(item, target)
            for key in self.audio[au]:
                if key not in registered:
                    self.issue(key, "audio_unregistered", False)

    def social(self):
        profile = BILI + "profile/profile.json"
        collections = BILI + "profile/collections.json"
        data = self.read(profile) if profile in self.files else {}
        uid = _id(data.get("uid"))
        home = None
        if profile in self.files:
            if not uid.isdigit():
                self.issue(profile, "invalid_profile_id")
            else:
                home = self.item(BILI, "profile", uid, url="https://space.bilibili.com/" + uid)
                self.attach(home, profile, profile[:-4] + "md", collections)
                for field in ("avatar_relpath", "banner_relpath"):
                    path = data.get(field)
                    if path:
                        if not _safe_path(path) or not path.startswith("profile/assets/"):
                            self.issue(profile, "invalid_profile_image")
                        elif BILI + path not in self.files:
                            self.issue(profile, "profile_image_missing", False)
                        else:
                            self.attach(home, BILI + path)
                            home["meta"][field] = BILI + path
                self.illustrations(home, profile, data, "assets")
        standalone = self.read(collections, list) if collections in self.files else None
        rows = data.get("collections")
        source = profile if rows is not None else collections
        if standalone is not None and rows is not None and rows != standalone:
            self.issue(collections, "collection_conflict")
        for pos, value in enumerate(_list(standalone if rows is None else rows), 1):
            row = _obj(value)
            info = _obj(row.get("meta")) or row
            kinds = [(k, _id(info.get(k + "_id"))) for k in ("season", "series") if _id(info.get(k + "_id"))]
            if len(kinds) != 1:
                self.issue(source, "collection_kind_unknown", False)
                if home:
                    home["meta"].setdefault("unknown_positions", []).append(pos)
                continue
            kind, ident = kinds[0]
            item = self.item(BILI, "collection", f"{kind}:{ident}", info.get("name") or info.get("title"))
            self.attach(item, source, collections)
            if home:
                self.link(home, item)
            item["meta"]["position"] = pos
            for field in ("members", "archives"):
                if isinstance(row.get(field), list):
                    item["meta"][field] = _members(row[field])
        for role in ("favorite", "dynamic", "article", "community"):
            for key in self.roles[role]:
                if not key.endswith(".json"):
                    continue
                if role == "community":
                    self.community(key)
                    continue
                data = self.read(key)
                if role == "favorite":
                    folder = _obj(data.get("folder"))
                    fid = _id(folder.get("id"))
                    if not fid:
                        self.issue(key, "invalid_favorite_id")
                        continue
                    item = self.item(BILI, role, fid, folder.get("title"))
                    self.attach(item, key, key[:-4] + "md", BILI + "favorites/index.md")
                    item["meta"].setdefault("snapshots", []).append({
                        "key": key, "members": _members(_list(data.get("medias")))})
                    continue
                self.post(key, role, data)

    def post(self, key, kind, data):
        ident = _id(data.get("id_str" if kind == "dynamic" else "cv_id"))
        if not ident or ident == "0":
            self.issue(key, "invalid_post_id")
            return
        if kind == "dynamic":
            basic = _obj(data.get("basic"))
            modules = _obj(data.get("modules"))
            date = _date(_obj(modules.get("module_author")).get("pub_ts"))
            major = _obj(_obj(modules.get("module_dynamic")).get("major"))
            title = _obj(major.get("opus")).get("title")
            item = self.item(BILI, kind, ident, title, date, "https://t.bilibili.com/" + ident)
            section = _section(_id(basic.get("comment_type") or 17) + ":" + _id(basic.get("comment_id_str") or ident))
            orig = _id(_obj(data.get("orig")).get("id_str"))
            if orig and orig != "0":
                item["meta"]["forwarded"] = orig
        else:
            info = _obj(data.get("meta"))
            item = self.item(BILI, kind, ident, info.get("title"), _date(info.get("publish_time")),
                             "https://www.bilibili.com/read/cv" + ident)
            section = "12:" + ident
            opus = _id(data.get("opus_id") or info.get("dyn_id_str") or info.get("opus_id")
                       or _obj(data.get("view")).get("dyn_id_str"))
            if opus:
                item["meta"]["opus_id"] = opus
        if not section or item["meta"].get("comment_key", section) != section:
            self.issue(key, "post_section_conflict")
        else:
            item["meta"]["comment_key"] = self.sections[key.rsplit("/", 1)[0]] = section
        self.attach(item, key, key[:-4] + "md")
        self.illustrations(item, key, data, "images")

    def illustrations(self, item, key, data, folder):
        directory = key.rsplit("/", 1)[0] + "/" + folder
        if directory not in self.dirs:
            return
        urls = {}
        for url in _illustration_urls(data):
            if url.startswith("//"):
                url = "https:" + url
            elif url.startswith(("bfs/", "/bfs/")):
                url = "https://i0.hdslb.com/" + url.lstrip("/")
            try:
                short = hashlib.sha1(url.encode("utf8")).hexdigest()[:10]
            except UnicodeError:
                self.issue(key, "invalid_image_url")
                continue
            urls.setdefault(short, len(urls) + 1)
        md = key[:-4] + "md"
        relative = set()
        if md in self.files:
            try:
                body = self.sources[md].read_text(encoding="utf-8-sig")
                for href in re.findall(r"!\[[^\]]*\]\(([^)]*)\)", body):
                    path = unquote(href).removeprefix("./")
                    if _safe_path(path) and path.startswith(folder + "/"):
                        relative.add(md.rsplit("/", 1)[0] + "/" + path)
            except (KeyError, ValueError, OSError):
                self.issue(md, "invalid_markdown")
        for file in self.dirs[directory]:
            match = re.search(r"/[0-9]+_([a-f0-9]{10})\.\w+$", file)
            pos = urls.get(match[1]) if match else None
            if pos or file in relative:
                self.attach(item, file)
                item["meta"].setdefault("illustrations", []).append({"file": file, "position": pos})

    def image_objects(self, key, root):
        records = {}
        try:
            with self.sources[key].open("r", encoding="utf-8-sig") as stream:
                for line in stream:
                    try:
                        row = _obj(json.loads(line, object_pairs_hook=_unique))
                    except (ValueError, RecursionError):
                        self.issue(key, "invalid_image_jsonl")
                        continue
                    src, digest, path = (row.get(k) for k in ("url_sha256", "sha256", "path"))
                    if (not isinstance(src, str) or not _HEX.fullmatch(src) or src in records
                            or not isinstance(path, str) or not isinstance(digest, str)
                            or not _HEX.fullmatch(digest)
                            or not re.fullmatch(rf"objects/{digest[:2]}/{digest}\.\w+", path)):
                        self.issue(key, "invalid_image_record")
                        continue
                    target = self.checked(key, root, row)
                    records[src] = {"file": target, "status": "available" if target else "missing"}
        except (KeyError, OSError, ValueError):
            self.issue(key, "invalid_image_jsonl")
        return records

    def evidence(self, key, root, record):
        result = {"status": "unresolved", "evidence": {}}
        reason = _id(record.get("reason"))
        if reason:
            result["reason"] = reason
        path = record.get("evidence")
        if isinstance(path, dict):
            data = path
        elif not path:
            self.issue(key, "evidence_missing", False)
            return result
        elif not _safe_path(path) or not path.endswith(".json") or classify(root + path)[0] != "evidence":
            self.issue(key, "invalid_evidence_path")
            return result
        else:
            target = root + path
            row = self.files.get(target)
            if not row:
                self.issue(key, "evidence_missing", False)
                return result
            digest = record.get("evidence_sha256")
            if not isinstance(digest, str) or not _HEX.fullmatch(digest) or (
                    row.get("sha256") and row["sha256"] != digest):
                self.issue(key, "evidence_mismatch")
                return result
            result["evidence_file"] = target
            data = self.read(target)
        result["status"] = "unavailable"
        for kind in ("original", "preview", "render"):
            entry = _obj(data.get(kind) or _obj(data.get("files")).get(kind))
            if not entry:
                continue
            info = _numbers(entry, ("decoded", "width", "height"))
            result["evidence"][kind] = info
            if entry.get("path"):
                if not _safe_path(entry["path"]) or classify(root + entry["path"])[0] != "evidence":
                    self.issue(key, "invalid_evidence_path")
                    continue
                file = self.checked(key, root, entry, "bytes" if "bytes" in entry else "size")
                if file:
                    info["file"] = file
                else:
                    result["status"] = "unresolved"
        return result

    def images(self, scope):
        root = BILI + scope + "/"
        links, index, unavailable = (root + f for f in ("links.json", "images.jsonl", "unavailable.json"))
        objects = self.image_objects(index, root) if index in self.files else {}
        if unavailable in self.files:
            data = self.read(unavailable)
            for src, record in data.items():
                if not _HEX.fullmatch(src) or not isinstance(record, dict) or src in objects:
                    self.issue(unavailable, "invalid_unavailable_record")
                    continue
                objects[src] = self.evidence(unavailable, root, record)
        positions = Counter()
        sources = self.read(links) if links in self.files else {}
        referenced = set()
        for url, refs in sources.items():
            if not isinstance(refs, list) or not url:
                self.issue(links, "invalid_image_links")
                continue
            try:
                src = _sha(url)
            except UnicodeError:
                self.issue(links, "invalid_image_url")
                continue
            referenced.add(src)
            record = objects.get(src, {"status": "unresolved"})
            if src not in objects:
                self.issue(links, "image_source_missing", False)
            for index_in_url, raw in enumerate(refs, 1):
                ref = dict(record, url_sha256=src, ref_index=index_in_url)
                if scope == "comment_images":
                    row = _obj(raw)
                    section = _section(row.get("section"))
                    rid = _id(row.get("rpid"))
                    pos = row.get("position")
                    if not section or not rid or type(pos) is not int or pos < 1:
                        self.issue(links, "invalid_comment_image")
                        continue
                    if section in self.parents and rid not in self.parents[section]:
                        self.issue(links, "image_comment_missing", False)
                    comparison = _sha(_comment_reference(url))
                    if (pos > self.picture_counts.get((section, rid), pos)
                            or self.pictures.get((section, rid, pos), comparison) != comparison):
                        self.issue(links, "comment_image_mismatch")
                        continue
                    item = self.item(BILI, "comment", section)
                    ref.update(section=section, rpid=rid, position=pos)
                    ref.update(_numbers(row, ("width", "height")))
                else:
                    if (not isinstance(raw, list) or len(raw) != 3 or not _id(raw[0])
                            or raw[1] not in ("author", "forwarded") or not _id(raw[2])):
                        self.issue(links, "invalid_card_image")
                        continue
                    did, origin, kind = _id(raw[0]), raw[1], raw[2]
                    positions[did, origin, kind] += 1
                    item = self.items.get((BILI, "dynamic", did))
                    if not item:
                        self.issue(links, "card_dynamic_missing", False)
                        continue
                    ref.update(dynamic_id=did, origin=origin, kind=kind, position=positions[did, origin, kind])
                item["meta"].setdefault("images", []).append(ref)
                self.attach(item, links, record.get("file"), record.get("evidence_file"))
                if "evidence" in record:
                    self.attach(item, unavailable)
                    for evidence in record["evidence"].values():
                        self.attach(item, evidence.get("file"))
                elif src in objects:
                    self.attach(item, index)
        if objects.keys() - referenced:
            self.issue(index if index in self.files else unavailable, "image_links_missing", False)

    def build(self):
        self.media()
        self.social()
        self.music()
        self.comments()
        for scope in _SCOPES:
            self.images(scope)
        self.link_comments()
        result = []
        for k in sorted(self.items):
            item = self.items[k]
            item["files"] = sorted(item["files"])
            item["links"] = [dict(kind=kind, id=ident) for kind, ident in item["links"]]
            result.append(item)
        for key in self.files.keys() - self.used:
            self.issue(key, "unassociated", False)
        issues = [dict(key=key, code=code, blocking=blocking) for key, code, blocking in sorted(self.issues)]
        return result, issues


def _members(rows):
    return [{name: _id(row[name]) for name in ("bvid", "id", "aid") if _id(row.get(name))}
            for row in map(_obj, rows)]


def _numbers(data, fields):
    return {field: data[field] for field in fields if type(data.get(field)) in (int, bool)}


def _illustration_urls(data):
    if isinstance(data, list):
        for child in data:
            yield from _illustration_urls(child)
    elif isinstance(data, dict):
        for field, value in data.items():
            if isinstance(value, str) and field in ("url", "src", "cover", "face", "top_photo", "l_img"):
                yield value
            elif field in ("html_text", "content") and isinstance(value, str):
                for url in re.findall(r"""<img\b[^>]*?\b(?:data-)?src=["']([^"']+)""", value, re.I):
                    yield unescape(url)
            elif field in ("image_urls", "origin_image_urls", "covers"):
                yield from (v for v in _list(value) if isinstance(v, str))
            elif isinstance(value, (dict, list)):
                yield from _illustration_urls(value)


def build_items(files: dict, sources: dict[str, Path]) -> tuple[list[dict], list[dict]]:
    """Index one full snapshot. Only text sources need to be on disk.

    A subtitle whose entire stem matches an info file has no language suffix.
    Correct its provisional language in the supplied file table as well.
    """
    return _Index(files, sources).build()
