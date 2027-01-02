"""Public Release notes, rendered from the same sealed files as the attachments."""

from collections import Counter, defaultdict
from contextlib import closing
import html
import json
from pathlib import Path
import re
import sqlite3
import zipfile

from github_release import release_text

ROOT = "https://github.com/chosenecho/weimingzi_archive"
KINDS = dict(
    dynamic="动态",
    article="专栏",
    video="视频",
    community="社区帖",
    music="音乐",
    favorite="收藏夹",
    profile="主页",
    attachments="共用附件",
    other="其他资料",
)
ROLES = dict(
    dynamic="动态内容",
    article="专栏正文",
    metadata="作品信息",
    playlist="分 P 目录",
    subtitle="字幕",
    danmaku="弹幕",
    comment="评论快照",
    comment_status="评论状态",
    profile="主页资料",
    image="图片",
    thumbnail="封面",
    registry="登记表",
    community="社区帖",
    favorite="收藏夹",
)
WORKS = {
    "dynamic": "条",
    "article": "篇",
    "video": "个",
    "community": "条",
    "music": "首",
}


def download(tag, name, label):
    return f"[{label}]({ROOT}/releases/download/{tag}/{name})"


def layout(tag, summary, details, instructions, base=None, parent=None):
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(
        encoding="utf8"
    )
    warning = "> [!WARNING]" + readme.split("> [!WARNING]", 1)[1].split("\n\n", 1)[0]
    warning = warning.replace("](archive/", f"]({ROOT}/blob/main/archive/")
    sections = [
        warning,
        "## 本批概览",
        summary,
        "## 变更记录" if base else "## 收录明细",
        details,
        "## 下载与使用",
        instructions,
    ]
    if base:
        links = f"[基线]({ROOT}/releases/tag/{base})"
        if parent != base:
            links += f" · [上一批]({ROOT}/releases/tag/{parent})"
        sections.append(links)
    sections += [
        "## 清单与校验",
        " · ".join(
            download(tag, name, label)
            for name, label in [
                ("CHANGES.jsonl", "逐项清单"),
                ("MANIFEST.json", "分包清单"),
                ("SHA256SUMS.txt", "SHA-256 校验和"),
            ]
        ),
    ]
    body = release_text("\n\n".join(sections))
    if len(body) > 120000:
        raise ValueError("Release notes too large")
    return body


def cell(value, limit=90):
    # Treat external titles as text, never as mentions, markup or table separators.
    text = " ".join(value.split()).replace("@", "＠")
    text = re.sub(r"https?://\S+", "〔链接〕", text)
    text = text[:limit] + "…" if len(text) > limit else text
    return re.sub(r"([\\|`*_[\]~])", r"\\\1", html.escape(text, quote=False))


def table(header, lines):
    shown = []
    size = 0
    for line in lines:
        if size + len(line) > 48000:
            break
        shown.append(line)
        size += len(line) + 1
    rest = len(lines) - len(shown)
    suffix = f"\n\n另有 {rest:,} 项，详见页末逐项清单。" if rest else ""
    return header + "\n" + "\n".join(shown) + suffix


def excerpt(dest, item):
    with zipfile.ZipFile(dest / item["asset"]) as package:
        with package.open(item["stored_path"]) as stream:
            if package.getinfo(item["stored_path"]).file_size > 4 * 1024**2:
                return ""
            data = json.load(stream)

    def field(*path):
        obj = data
        for key in path:
            if not isinstance(obj, dict):
                return ""
            obj = obj.get(key)
        return obj if isinstance(obj, str) else ""

    prefix = ("modules", "module_dynamic")
    return field(*prefix, "desc", "text") or field(
        *prefix, "major", "opus", "summary", "text"
    )


def content_changes(items, previous):
    """Describe the content once even when several formats carry it."""
    labels = {False: set(), True: set()}
    for row, item in items:
        part, role, lang = row["part"], row["role"], row["language"]
        label = ROLES.get(role, "相关资料")
        if role == "subtitle" and lang:
            language = {
                "zh": "中文",
                "zh-Hans": "简体中文",
                "zh-Hant": "繁体中文",
                "en": "英文",
                "ja": "日文",
            }.get(lang, cell(lang) + " ")
            label = language + label
        if part:
            label = cell(part) + " " + label
        existed = item["action"] == "update" or (part, role, lang) in previous
        labels[existed].add(label)
    labels[False] -= labels[True]
    return "；".join(
        verb + "、".join(sorted(labels[old]))
        for old, verb in [(False, "补充"), (True, "更新")]
        if labels[old]
    )


def work_label(kind, code, name):
    label = cell(name or code)
    if kind == "dynamic" and code.isdigit():
        return f"{label} · [原动态](https://t.bilibili.com/{code})"
    return f"{label} · {cell(code)}" if name else label


def archive_details(dest, m):
    changes = [
        json.loads(line) for line in (dest / "CHANGES.jsonl").read_bytes().splitlines()
    ]
    pattern = m["tag"] + "-*.zip"
    if len(changes) != m["files"]:
        raise ValueError("Incomplete changelog")
    if m.get("ordered_versions") is True:
        changes = list({item["key"]: item for item in changes}.values())
    uri = (dest / "catalog.sqlite").resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = {
            r["stored_path"]: r
            for r in db.execute(
                "SELECT * FROM inventory WHERE asset GLOB ?", (pattern,)
            )
        }
        prior = defaultdict(set)
        for row in db.execute(
            "SELECT DISTINCT platform,target_id,kind,code,part,role,language FROM files WHERE asset NOT GLOB ?",
            (pattern,),
        ):
            prior[tuple(row[:4])].add(tuple(row[4:]))
    groups = defaultdict(list)
    for item in changes:
        row = rows[item["stored_path"]]
        if row["kind"] in WORKS:
            key = tuple(row[k] for k in ("platform", "target_id", "kind", "code"))
            groups[key].append((row, item))
    if len(rows) != len(changes):
        raise ValueError("Incomplete changelog")

    added, updated = [], []
    counts = Counter()
    for key, items in sorted(
        groups.items(), key=lambda g: (g[1][0][0]["published"] or "9999", g[0])
    ):
        platform, _, kind, code = key
        first = items[0][0]
        name = first["title"]
        if not name and kind == "dynamic":
            for row, item in items:
                if row["source_path"].endswith("/dynamic.json"):
                    name = excerpt(dest, item)
                    # Prefer a complete opening sentence over a cut-off paragraph.
                    opening = re.split(r"(?<=[。！？])", name, maxsplit=1)[0]
                    if len(name) > 60 and len(opening) >= 12:
                        name = opening
                    break
        site = "B 站" if platform == "bilibili" else "YouTube"
        day = first["published"] or "—"
        line = f"| {day} | {site} · {KINDS[kind]} | {work_label(kind, code, name)} |"
        if key in prior:
            updated.append(f"{line} {content_changes(items, prior[key])} |")
        else:
            added.append(line)
            counts[kind] += 1

    summary, sections = [], []
    header = "| 作品发布日期 | 类型 | 标题或原文摘录 |"
    if added:
        headline = "、".join(
            f"{n:,} {WORKS[k]}{KINDS[k]}" for k, n in sorted(counts.items())
        )
        summary.append(f"新收录 **{headline}**。")
        sections.extend(
            ["### 新增作品", table(header + "\n| --- | --- | --- |", added)]
        )
    if updated:
        summary.append(f"**{len(updated):,} 个已有作品**的归档资料有更新。")
        sections.extend(
            [
                "### 已有作品更新",
                table(header + " 更新内容 |\n| --- | --- | --- | --- |", updated),
            ]
        )
    elif added:
        summary.append("已有作品无更新。")
    if not sections:
        return "本批仅更新附属资料。", "没有新增作品或已有作品更新。"
    return "".join(summary), "\n\n".join(sections)


def archive_notes(dest, m):
    summary, detail = archive_details(dest, m)
    tag = m["tag"]
    packages = m["packages"]
    files = (
        download(tag, packages[0]["name"], "下载本批 ZIP")
        if len(packages) == 1
        else f"下载本页全部 {len(packages)} 个 ZIP"
    )
    catalog = download(tag, "catalog.sqlite", "下载累计 SQLite 目录")
    usage = f"{files} · {catalog}\n\n已有上一批资料时，将本批 ZIP 解压到原目录，保留 `馆藏/` 层级，并使用新版 `catalog.sqlite`。首次收集请从基线开始依次取齐各批 ZIP。本批不含音视频。"
    return layout(tag, summary, detail, usage, m["base"], m["parent"])


def asr_notes(dest, m, count):
    rows = [
        json.loads(line) for line in (dest / "CHANGES.jsonl").read_bytes().splitlines()
    ]
    if len(rows) != count or not rows or any(r["operation"] != "add" for r in rows):
        raise ValueError("Invalid ASR changes")
    lines = []
    total = 0
    for row in rows:
        key = row["item_id"]
        day, title = row["pub"], row["title"]
        duration = round(row["duration_sec"])
        total += row["duration_sec"]
        lines.append(
            f"| {day} | {cell(title)} | `{key}` | {duration // 3600:02}:{duration // 60 % 60:02}:{duration % 60:02} |"
        )
    summary = f"新增 **{count:,} 条 B 站机器转写**，合计约 {total / 60:,.1f} 分钟。每个分 P 单独计数。"
    detail = table(
        "| 作品发布日期 | 新增转写 | 视频标识 | 时长 |\n| --- | --- | --- | ---: |",
        sorted(lines),
    )

    links = " · ".join(
        download(
            m["tag"],
            a["name"],
            {
                "text+srt": "正文与字幕",
                "word-json": "词级时间戳",
                "sqlite-db": "本批 SQLite 目录",
            }[a["kind"]],
        )
        for a in m["assets"]
    )
    return layout(
        m["tag"],
        summary,
        detail,
        links
        + "\n\n机器识别可能有误。将所需分包解压到同一目录。本批数据库只登记新增转写，请保留基线库。",
        m["base_tag"],
        m["parent_tag"],
    )
