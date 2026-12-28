"""Read a completed downloads tree. Work copies and local decisions never enter Git."""
from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import privacy
from manifest import (TARGETS, Snapshot, canonical, decode, direct, disjoint,
                      require, safe_parts, sha, split_key)

_MEDIA = {"video", "audio", "music"}
_BILI = "bilibili/bili_23191782/"
_EXT = (".part", ".ytdl", ".tmp", ".lock", ".partial", ".db-shm", ".db-wal")
_TMP_AUDIO = re.compile(r"tmp[a-z0-9_]{8}/audio\.m4a$", re.I)


def _identity(path: Path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
        raise ValueError("非普通输入")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _key_id(key: str):
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


class _PublicStream(io.RawIOBase):
    """Only replace reviewed metadata bytes in the ranges being read."""

    def __init__(self, source):
        super().__init__()
        self._file = io.FileIO(source.path, "r")
        self.edits = source.edits
        self.original = source.original

    def readinto(self, buffer):
        start = self.tell()
        count = self._file.readinto(buffer)
        if count:
            if self.original is not None:
                self.original.update(memoryview(buffer)[:count])
            for offset, value in _slices(start, count, self.edits):
                buffer[offset:offset + len(value)] = value
        return count

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self._file.tell()

    def seek(self, offset, whence=0):
        return self._file.seek(offset, whence)

    def fileno(self):
        return self._file.fileno()

    def close(self):
        if hasattr(self, "_file"):
            self._file.close()
        super().close()


def _slices(start, length, edits):
    end = start + length
    for at, value in edits:
        lo, hi = max(start, at), min(end, at + len(value))
        if lo < hi:
            yield lo - start, value[lo-at:hi-at]


@dataclass(frozen=True)
class PublicMKV:
    """A bounded, read-only public view. Do not create a second media library."""
    path: Path
    edits: tuple
    original: object = None

    def __post_init__(self):
        end = 0
        require(self.edits, "未找到可脱敏附件")
        for at, value in self.edits:
            require(at >= end and value and isinstance(value, bytes), "元数据替换范围异常")
            end = at + len(value)
        require(end <= self.lstat().st_size, "元数据范围越界")

    def open(self, mode):
        require(mode == "rb", "公开视图只读")
        # A part can end mid-buffer. Never attribute a read-ahead from the next
        # part to the private original fingerprint.
        raw = _PublicStream(self)
        return raw if self.original is not None else io.BufferedReader(raw)

    def lstat(self):
        return self.path.lstat()

    def is_symlink(self):
        return self.path.is_symlink()

    def is_file(self):
        return self.path.is_file()

    def hashes(self):
        original, public = hashlib.sha256(), hashlib.sha256()
        with self.path.open("rb") as stream:
            start = 0
            for raw in iter(lambda: stream.read(1024 * 1024), b""):
                original.update(raw)
                cursor = 0
                for offset, value in _slices(start, len(raw), self.edits):
                    public.update(raw[cursor:offset])
                    public.update(value)
                    cursor = offset + len(value)
                public.update(raw[cursor:])
                start += len(raw)
        return original.hexdigest(), public.hexdigest()


def _entries(root):
    # Never follow a link or descend into a different creator's directory.
    stack = [(root, "")]
    while stack:
        base, prefix = stack.pop()
        with os.scandir(base) as it:
            for entry in sorted(it, key=lambda e: e.name):
                key = prefix + entry.name
                path = Path(entry.path)
                depth = key.count("/")
                if entry.is_symlink() or getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                    yield key, "linked"
                elif entry.is_dir(follow_symlinks=False):
                    if (depth == 0 and key not in TARGETS or
                            depth == 1 and TARGETS.get(key.split("/")[0]) != entry.name):
                        yield key, "foreign_tree"
                    elif entry.name.casefold() in (".git", ".state", ".biliyt", "cookies", "credentials"):
                        yield key, "runtime_tree"
                    else:
                        stack.append((path, key + "/"))
                else:
                    yield key, ""


def _selected(root, keys):
    # Windows also resolves case variants and 8.3 aliases. Only accept the
    # exact spelling on disk, even when a caller submits a small delta.
    entries = {}
    for key in sorted(set(keys)):
        split_key(key)
        path = direct(root / key)
        base = root
        for name in key.split("/"):
            if base not in entries:
                with os.scandir(base) as it:
                    entries[base] = {e.name for e in it}
            require(name in entries[base], "指定路径与实际文件名不一致")
            base = base / name
        require(path.is_file(), "指定的交付路径不存在")
        yield key, ""


@dataclass
class Intake:
    root: Path
    work: Path
    files: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    decisions: dict = field(default_factory=dict)
    originals: dict = field(default_factory=dict)
    public_names: dict = field(default_factory=dict)
    blocked: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    trees: Counter = field(default_factory=Counter)
    items: list = field(default_factory=list)
    deferred: int = 0
    scanned: int = 0

    def decision(self, key, outcome, reasons=()):
        # A private report can match against the input by relative-key digest.
        self.decisions[key] = (outcome, list(reasons))

    def issue(self, key, code, blocking=True):
        (self.blocked if blocking else self.warnings).append({"ref": _key_id(key), "code": code})

    def report(self, *, detail=False):
        counts = Counter(x[0] for x in self.decisions.values())
        reasons = Counter(code for _, codes in self.decisions.values() for code in codes)
        attached = Counter(k for item in self.items for k in item["files"])
        unresolved = 0
        for item in self.items:
            if item["kind"] == "comment":
                comments = item["meta"].get("comments", [])
                present = {row["id"] for row in comments}
                unresolved += sum(row["parent"] != "root" and row["parent"] not in present
                                  for row in comments)
        report = {
            "input_files": self.scanned, "dispositions": dict(counts),
            "completed": self.scanned - counts["temporary"], "other_trees": dict(self.trees),
            "reasons": dict(reasons), "deferred": self.deferred,
            "paths": len(self.files), "roles": dict(Counter(r["role"] for r in self.files.values())),
            "objects": dict(Counter(i["kind"] for i in self.items)),
            "associations": {"attached_paths": len(attached), "unassociated_paths": len(self.files)-len(attached),
                             "shared_paths": sum(n > 1 for n in attached.values()),
                             "object_links": sum(len(i["links"]) for i in self.items),
                             "bili_missing_direct_parents": unresolved},
            "bytes": sum(r["size"] for r in self.files.values()),
            "errors": self.blocked, "warnings": self.warnings,
        }
        if detail:
            report["decisions"] = [
                {"ref": _key_id(k), "status": d, "reasons": reasons,
                 "digest_deferred": k in self.files and not self.files[k].get("sha256")}
                for k, (d, reasons) in sorted(self.decisions.items())
            ]
        require(sum(counts.values()) == self.scanned, "接收账目不平")
        return report

    def ready(self):
        require(not self.deferred, "存在尚未核验的媒体，不能封版")
        require(not self.blocked and not any(d == "pending" for d, _ in self.decisions.values()),
                "存在待处置文件或关联错误，请先查看接收报告")

    def coverage(self):
        """Counts safe for a snapshot. Never export the private intake ledger."""
        summary = self.report()
        missing_audio = Counter()
        status = Counter()
        for item in self.items:
            if item["kind"] == "video":
                roles = {self.files[k]["role"] for k in item["files"]}
                if "video" in roles and "audio" not in roles:
                    missing_audio[item["platform"]] += 1
            elif item["kind"] == "youtube_comment":
                status[item["meta"].get("status", "unknown")] += 1
        return {"batch": summary["dispositions"], "roles": summary["roles"],
                "objects": summary["objects"], "redacted": sum(f["redacted"] for f in self.files.values()),
                "videos_without_external_audio": dict(missing_audio),
                "youtube_comment_status": dict(status),
                "warnings": dict(Counter(w["code"] for w in self.warnings))}

    def _copy(self, key, data):
        path = self.work / (_key_id(key) + ".public")
        # Maintain the extension for callers classifying JSON/JSONL sources.
        path = path.with_suffix(".public" + Path(key).suffix)
        with tempfile.NamedTemporaryFile(dir=self.work, delete=False) as f:
            f.write(data)
            tmp = Path(f.name)
        tmp.replace(path)
        self.sources[key] = path

    def rewrite(self, key, doc, *, lines=False):
        privacy.ensure_public(doc)
        data = b"".join(canonical(v) for v in doc) if lines else canonical(doc)
        self._copy(key, data)
        self.files[key].update(size=len(data), sha256=hashlib.sha256(data).hexdigest(), redacted=True)
        self.decision(key, "redacted", self.decisions[key][1] + ["linked_digest"])

    def accept(self, key, defer_media):
        from relations import classify
        path = self.root / key
        self.scanned += 1
        try:
            platform, target, relative = split_key(key)
            if relative.lower().endswith(_EXT) or (_TMP_AUDIO.fullmatch(relative)
                                                    and not path.with_suffix(".info.json").exists()):
                self.decision(key, "temporary", ["incomplete_or_temp"])
                return
            role, lang = classify(key)
            state = _identity(path)
            if state[2] == 0 and role in _MEDIA | {"thumbnail", "image"}:
                self.decision(key, "pending", ["empty_media"])
                return
            decision, data, reasons = privacy.inspect_file(path, key, role)
            source = path
            if decision == "pending" and reasons == ["sensitive_embedded_json"] and role == "video":
                source = PublicMKV(path, tuple(sorted(privacy.mkv_edits(path))))
                reviewed, _, issues = privacy.inspect_file(source, key, role)
                if reviewed == "original":
                    decision, reasons = "redacted", ["embedded_download_fields"]
                else:
                    reasons = issues
            self.decision(key, decision, reasons)
            if decision in ("excluded", "pending"):
                return
            if defer_media and role in ("video", "audio"):
                require(_identity(path) == state, "盘点期间输入变化")
                self.deferred += 1
                self.sources[key] = source
                self.files[key] = dict(platform=platform, target_id=target, path=relative, role=role,
                                       language=lang or "", size=state[2], sha256="",
                                       redacted=decision == "redacted", parts=[])
                return
            if isinstance(source, PublicMKV):
                original, digest = source.hashes()
            else:
                original = digest = sha(path)
            if _identity(path) != state:
                self.decision(key, "pending", ["changed_during_read"])
                return
            self.originals[key] = {"size": state[2], "sha256": original}
            self.sources[key] = source
            size = state[2]
            if data is not None:
                self._copy(key, data)
                digest, size = hashlib.sha256(data).hexdigest(), len(data)
            self.files[key] = dict(platform=platform, target_id=target, path=relative,
                                   role=role, language=lang or "", size=size, sha256=digest,
                                   redacted=decision == "redacted", parts=[])
        except (OSError, ValueError, UnicodeError):
            self.decision(key, "pending", ["unsafe_or_unreadable"])
            self.files.pop(key, None)
            self.sources.pop(key, None)

    def _registered(self, key, ref, *, digest="sha256", size="size"):
        """Check declared original bytes *before* fixing a public derivative."""
        if key not in self.files:
            if key in self.decisions:
                raise ValueError("登记项引用未准入原件")
            return False
        row = self.files[key]
        original = self.originals.get(key, row)
        if digest in ref:
            require(ref[digest] == original["sha256"], "登记文件摘要错误")
        if size in ref:
            require(ref[size] == original["size"], "登记文件长度错误")
        if not row["redacted"]:
            return False
        changed = False
        for field_name, value in ((digest, row["sha256"]), (size, row["size"])):
            if field_name in ref and ref[field_name] != value:
                ref[field_name] = value
                changed = True
        return changed

    def _music(self, key):
        doc = decode(self.sources[key].read_bytes())
        changed = False
        for item in doc["items"]:
            for name, ref in item["files"].items():
                safe_parts(name)
                changed |= self._registered(_BILI + "audio/" + name, ref)
        if changed:
            self.rewrite(key, doc)

    def _images(self, folder):
        links = folder + "links.json"
        ledger = folder + "images.jsonl"
        missing = folder + "unavailable.json"
        remap = {}
        renamed = {}
        if links in self.originals and self.files[links]["redacted"]:
            original = decode((self.root / links).read_bytes())
            public = decode(self.sources[links].read_bytes())
            require(len(original) == len(public), "来源脱敏发生碰撞")
            # The privacy pass preserves JSON object order. Confirm every group still has its references.
            for (url, before), (clean, after) in zip(original.items(), public.items()):
                require(before == after, "来源引用在脱敏时发生变化")
                if url != clean:
                    remap[_key_id(url)] = _key_id(clean)
        if ledger in self.sources:
            rows = []
            changed = False
            for line in self.sources[ledger].read_bytes().splitlines():
                if not line.strip():
                    continue
                row = decode(line)
                safe_parts(row["path"])
                if row["url_sha256"] in remap:
                    row["url_sha256"] = remap[row["url_sha256"]]
                    changed = True
                key = folder + row["path"]
                old_hash = row["sha256"]
                if self._registered(key, row):
                    # An object's filename is its content address. Keep the
                    # original private name out of the public registry too.
                    ext = Path(row["path"]).suffix
                    require(row["path"] == f"objects/{old_hash[:2]}/{old_hash}{ext}",
                            "图片原路径与内容地址不符")
                    new_hash = row["sha256"]
                    row["path"] = f"objects/{new_hash[:2]}/{new_hash}{ext}"
                    renamed[key] = folder + row["path"]
                    changed = True
                rows.append(row)
            if changed:
                require(len({r["url_sha256"] for r in rows}) == len(rows), "图片来源冲突")
                self.rewrite(ledger, rows, lines=True)
        edited = {k for k, row in self.files.items() if k.startswith(folder + "objects/")
                  and k in self.originals and row["redacted"]}
        require(edited == renamed.keys(), "脱敏图片缺少原始登记")
        for old, new in renamed.items():
            row = self.files.pop(old)
            source = self.sources.pop(old)
            if new in self.files:
                require(self.files[new]["sha256"] == row["sha256"]
                        and self.files[new]["size"] == row["size"], "公开图片路径冲突")
            self.files[new] = dict(row, path=split_key(new)[2])
            self.sources[new] = source
            self.public_names[old] = new
        if missing in self.sources:
            doc = decode(self.sources[missing].read_bytes())
            changed = False
            for source, record in doc.items():
                require(source not in remap, "敏感来源涉及现存证据，需逐项处置")
                safe_parts(record["evidence"])
                evidence = folder + record["evidence"]
                if evidence in self.sources:
                    data = decode(self.sources[evidence].read_bytes())
                    for name in ("original", "preview", "render"):
                        asset = data.get(name) or {}
                        if asset.get("path"):
                            safe_parts(asset["path"])
                            self._registered(folder + asset["path"], asset, size="bytes")
                changed |= self._registered(evidence, record, digest="evidence_sha256", size="evidence_bytes")
            if changed:
                self.rewrite(missing, doc)

    def associate(self):
        from relations import build_items
        registry = _BILI + "audio/registry.json"
        tasks = [(registry, self._music)] if registry in self.sources else []
        tasks += [(_BILI + name + "/", self._images) for name in ("comment_images", "card_images")]
        for key, process in tasks:
            try:
                process(key)
            except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError):
                self.issue(key, "registration_or_redaction_conflict")
        self.items, issues = build_items(self.files, self.sources)
        for issue in issues:
            self.issue(issue["key"], issue["code"], issue["blocking"])


    def inherit(self, parent: Snapshot, store: Path, withdraw):
        from restore import restore
        removed = set(withdraw)
        require(removed <= parent.files.keys(), "撤回路径不属于所选父快照")
        require(removed.isdisjoint(self.decisions), "撤回与本次交付重叠")
        for key, row in parent.files.items():
            if key in removed or key in self.files:
                continue
            if key in self.decisions:
                self.issue(key, "inherited_but_not_admitted")
            self.files[key] = dict(row)
        # Only read the parent's structured sources required for association.
        # A partial delivery must not need any historical media on the input side.
        reuse = sorted(k for k in parent.files if k not in removed and k not in self.sources
                       and k not in self.decisions and k.lower().endswith((".json", ".jsonl", ".md")))
        if reuse:
            output = self.work / "previous"
            restore(store, parent.files, parent.volumes, reuse, output)
            self.sources.update({k: output / "downloads" / k for k in reuse})


def collect(downloads: Path, work: Path, *, keys=None, defer_media=False,
            parent: Snapshot | None = None, store: Path | None = None, withdraw=()) -> Intake:
    """Accept a whole root or an explicit batch of keys into a fresh private scratch folder."""
    root, work = direct(downloads), direct(work)
    require(root.is_dir(), "下载根不存在")
    require(parent is None or store is not None, "缺少父版本存储")
    require(parent is not None or not withdraw, "基线不能撤回路径")
    disjoint(root, work, *([store] if store is not None else []))
    work.mkdir(parents=True, exist_ok=False)
    stage = Intake(root, work)
    for key, reason in _entries(root) if keys is None else _selected(root, keys):
        if reason:
            stage.trees[reason] += 1
            stage.issue(key, reason, blocking=reason == "linked")
        else:
            stage.accept(key, defer_media)
    if parent is not None:
        stage.inherit(parent, store, withdraw)
    stage.associate()
    return stage
