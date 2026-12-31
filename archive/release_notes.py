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
    dynamic="动态正文",
    article="专栏正文",
    metadata="元数据",
    subtitle="字幕",
    danmaku="弹幕",
    comment="评论",
    comment_status="评论状态",
    profile="主页资料",
    image="图片",
    thumbnail="封面",
    registry="登记表",
    community="社区帖",
    favorite="收藏夹",
)
SHARED = dict(card_images="卡片图片", comment_images="评论图片", audio="音乐登记")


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


def cell(value):
    # Treat external titles as text, never as mentions, markup or table separators.
    text = " ".join(value.split()).replace("@", "＠")
    text = re.sub(r"https?://\S+", "〔链接〕", text)
    text = text[:44] + "…" if len(text) > 45 else text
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


def counts(counter, labels):
    return "、".join(
        f"{labels.get(k, k)} {v:,} 份" for k, v in sorted(counter.items()) if v
    )


def archive_details(dest, m):
    changes = [
        json.loads(line) for line in (dest / "CHANGES.jsonl").read_bytes().splitlines()
    ]
    pattern = m["tag"] + "-*.zip"
    uri = (dest / "catalog.sqlite").resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = {
            r["stored_path"]: r
            for r in db.execute(
                "SELECT * FROM inventory WHERE asset GLOB ?", (pattern,)
            )
        }
        prior = set(
            map(
                tuple,
                db.execute(
                    "SELECT DISTINCT platform,target_id,kind,code FROM files WHERE asset NOT GLOB ?",
                    (pattern,),
                ),
            )
        )
    groups = defaultdict(list)
    totals = {"add": Counter(), "update": Counter()}
    for item in changes:
        r = rows[item["stored_path"]]
        key = tuple(r[k] for k in ("platform", "target_id", "kind", "code"))
        groups[key].append((r, item))
        totals[item["action"]][r["role"]] += 1
    if len(changes) != m["files"] or len(rows) != len(changes):
        raise ValueError("Incomplete changelog")
    lines = []
    new = Counter()
    for key, items in sorted(
        groups.items(), key=lambda g: (g[1][0][0]["published"] or "9999", g[0])
    ):
        platform, _, kind, code = key
        r = items[0][0]
        label = KINDS.get(kind, kind)
        if kind in ("attachments", "profile"):
            name = SHARED.get(code, "主页与合集" if kind == "profile" else code)
            day = "—"
        else:
            day = r["published"] or "—"
            name = r["title"]
            if not name and kind == "dynamic":
                for row, item in items:
                    if row["source_path"].endswith("/dynamic.json"):
                        name = excerpt(dest, item)
                        break
            if key not in prior and kind in (
                "dynamic",
                "article",
                "video",
                "community",
                "music",
            ):
                new[label] += 1
        link = cell(code)
        if kind == "dynamic" and code.isdigit():
            link = (
                f"[原动态](https://t.bilibili.com/{code})"
                if name
                else f"[{code}](https://t.bilibili.com/{code})"
            )
        site = "B 站" if platform == "bilibili" else "YouTube"
        detail = []
        for action, verb in [("add", "新增"), ("update", "更新")]:
            roles = Counter(
                row["role"] for row, item in items if item["action"] == action
            )
            if roles:
                detail.append(verb + counts(roles, ROLES))
        desc = cell(name)
        if kind not in ("attachments", "profile"):
            desc = (desc + " · " if desc else "") + link
        lines.append(f"| {day} | {site} · {label} | {desc} | {'；'.join(detail)} |")
    headline = "、".join(
        f"{n:,} {'条' if k in ('动态', '社区帖') else '篇' if k == '专栏' else '个'}{k}"
        for k, n in sorted(new.items())
    )
    intro = f"新收录 **{headline}**。" if headline else ""
    summary = (
        intro
        + f"本批共 **{len(changes):,} 份文件**，新增 {sum(totals['add'].values()):,} 份，更新 {sum(totals['update'].values()):,} 份。"
    )
    detail = table(
        "| 作品发布日期 | 类型 | 标题、原文摘录或标识 | 文件变化 |\n| --- | --- | --- | --- |",
        lines,
    )
    detail += "\n\n" + "\n".join(
        f"- **{verb}** {counts(totals[action], ROLES)}。"
        for action, verb in [("add", "新增"), ("update", "更新")]
        if totals[action]
    )
    detail += (
        "\n\n同一内容的 JSON 和 Markdown 分别计为文件。主页和共用附件不计入作品数。"
    )
    return summary, detail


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
        stem = Path(next(p for p in row["files"] if p.endswith(".txt"))).stem
        day, title = stem.split(" - ", 1)
        title = title.removesuffix(f" [{key}]")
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
    detail += "\n\n每条均含 TXT 正文、SRT 字幕和带逐词时间戳的 JSON。机器识别可能有误。"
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
        + "\n\n将所需分包解压到同一目录。本批数据库只登记新增转写，请保留基线库。",
        m["base_tag"],
        m["parent_tag"],
    )
