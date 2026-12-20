# weimingzi_archive — 未明子公开内容与文字稿归档

这里收集并整理了 **未明子**（`weimingzi` / `wujixuanshi`，B 站 [`UID 23191782`](https://space.bilibili.com/23191782) · YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)）公开发布过的视频文字稿、字幕、动态、专栏和精选评论，方便直接在线查找，或一键下载到电脑里做全文关键词搜索。

因为全集文件比较大，本仓库只放了**目录清单和下载脚本**，实际文字稿和压缩包都托管在 [GitHub Releases](https://github.com/chosenecho/weimingzi_archive/releases) 里按需获取。

> [!WARNING]
> **免责声明与二创警告：使用该项目二创，不获得任何人的授权。**
>
> - 本项目只做公开内容的个人检索与资料备份。仓库里的 [MIT 开源协议](LICENSE) **只管脚本和说明文档本身**，不管里面收录的视频文案、字幕、图片和评论（具体权利归属见 [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md)）。
> - **使用该项目二创，不获得任何人的授权**（包括原作者/权利人、第三方素材权利人、原平台以及本仓库维护者）。如果你想拿这些内容去做剪辑、二创、转载、配音、商用或训练模型，必须自己向对应权利人申请授权，并自行承担一切法律与平台风险。
> - 本项目维护者不对任何二创行为作背书或担保，也不承担任何连带责任。

## 这里面有什么？

按用途分成了三类内容（只存文字、图片和记录，**不包含** `.mp4` 视频和音频文件）：

- **整理好的阅读版文字稿（`polished`）**：把视频语音自动断句、纠错并排版成了带 `# 标题` 的 Markdown 文章（共 1,797 个视频、2,088 个分P，约 2,411 万字），最适合直接阅读。
- **原始语音转文字与字幕（`asr`）**：基于 `qwen3-asr` 转出来的纯文本 `.txt` 和带时间轴的 `.srt` 字幕（总计约 1,690 小时音频，另附逐字时间轴 `.json`）。
- **动态、专栏、视频信息与评论（`archive`）**：B 站与 YouTube 的视频清单、2,784 条动态、71 篇专栏、21.7 万条精选评论，以及配图、封面和本地搜索数据库。

## 怎么用？

### 方式一：不想下载，直接在网页上查目录

点开下面任意一个表格链接，就可以在 GitHub 上直接按标题、日期或 BV 号 / YouTube ID 查找对应期数：

| 内容 | B 站（`bili_23191782`） | YouTube（`yt_wujixuanshi`） |
| --- | --- | --- |
| **视频清单** | [`videos_bili_23191782.csv`](catalog/videos_bili_23191782.csv) | [`videos_yt_wujixuanshi.csv`](catalog/videos_yt_wujixuanshi.csv) |
| **语音逐字稿目录** | [`asr_bili_23191782.csv`](catalog/asr_bili_23191782.csv) | [`asr_yt_wujixuanshi.csv`](catalog/asr_yt_wujixuanshi.csv) |
| **润色文字稿目录** | [`polished_bili_23191782.csv`](catalog/polished_bili_23191782.csv) | [`polished_yt_wujixuanshi.csv`](catalog/polished_yt_wujixuanshi.csv) |
| **动态与专栏目录** | [`dynamics_bili_23191782.csv`](catalog/dynamics_bili_23191782.csv) · [`articles_bili_23191782.csv`](catalog/articles_bili_23191782.csv) | — |

### 方式二：下载到电脑上阅读或搜索

只要电脑上装了 **Python 3.10 及以上版本**就能用（不需要额外安装任何第三方库）：

```bash
git clone https://github.com/chosenecho/weimingzi_archive.git
cd weimingzi_archive

# 先看看都有哪些包、分别有多大（这一步不会下载）
python scripts/restore.py --preset full --list

# 一键下载常用轻量版（包含文字稿、字幕、Markdown 和搜索库，自动校验并合并更新）
python scripts/restore.py --preset light
```

下载完之后，可以直接用下面这行命令搜某句话出自哪个视频（注意：本地搜词至少要输入 3 个字，比如 `'黑格尔'`）：

```bash
python -c "import sqlite3; c=sqlite3.connect('data/db/biliyt.db'); print(c.execute(\"SELECT kind, published_at, display_title FROM search_fts WHERE search_fts MATCH '黑格尔' LIMIT 5\").fetchall())"
```

如果只想下其中一部分，可以按需要挑着下：

```bash
# 只下整理好的阅读版文字稿（推荐普通阅读用这个，体积最小）
python scripts/restore.py --modules polished --preset light

# 只下语音转文字（.txt 和 .srt 字幕）
python scripts/restore.py --modules asr --preset light

# 只下动态/专栏/视频归档，并且把配图和封面也一起下下来
python scripts/restore.py --modules archive --preset media

# 只下某一个版本、只下 YouTube 分组，或从已经下载好的本地文件夹恢复
python scripts/restore.py --tag archive-base-2017.12.14-2026.11.27-r2 --preset media --groups yt_wujixuanshi
python scripts/restore.py --src-dir ./downloaded_release --preset light
```

## 当前收录进度

脚本会自动读取 [`catalog/releases.json`](catalog/releases.json)，把基础包和后续的每周更新包按顺序下载并拼好：

<!-- AUTO_SNAPSHOT_TABLE_START -->
| 发布流 | 类型与版本 | 时间跨度 | 覆盖内容 | 在线目录与账本 |
| --- | --- | --- | --- | --- |
| **ASR 转录** (`asr`) | 基线 [`asr-base-2017.12.14-2026.11.26`](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-base-2017.12.14-2026.11.26) | 2017-12-14 ~ 2026-11-26 | 2,088 条记录、1,690.18h、2,088 份 `.txt`、2,088 份 `.srt`、1,983 份词级 `.json`；压缩 475.86 MiB；8 个分包；6,160 个文件 | [`asr_bili`](catalog/asr_bili_23191782.csv) · [`asr_yt`](catalog/asr_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/asr-base-2017.12.14-2026.11.26/MANIFEST.json) |
| **ASR 转录** (`asr`) | 增量 [`asr-delta-2026.12.13-2026.12.13`](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-delta-2026.12.13-2026.12.13) | 2026-12-13 ~ 2026-12-13 | 时间段新增或更新的发布内容与增量索引库；压缩 111.60 KiB；3 个分包；4 个文件 | [`MANIFEST`](manifests/asr-delta-2026.12.13-2026.12.13/MANIFEST.json) |
| **多平台归档** (`archive`) | 基线 [`archive-base-2017.12.14-2026.11.27-r2`](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-base-2017.12.14-2026.11.27-r2) | 2017-12-14 ~ 2026-11-27 | 1,799 条视频、2,776 条动态、71 篇专栏、216,971 条精选评论、1,906 份平台 `.srt`、4,527 张图片/封面；压缩 1.20 GiB；12 个分包；23,375 个文件 | [`videos_bili`](catalog/videos_bili_23191782.csv) · [`videos_yt`](catalog/videos_yt_wujixuanshi.csv) · [`dynamics`](catalog/dynamics_bili_23191782.csv) · [`articles`](catalog/articles_bili_23191782.csv) · [`MANIFEST`](manifests/archive-base-2017.12.14-2026.11.27-r2/MANIFEST.json) |
| **多平台归档** (`archive`) | 增量 [`archive-delta-2026.11.30-2026.12.06`](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.11.30-2026.12.06) | 2026-11-30 ~ 2026-12-06 | 时间段新增或更新的发布内容与增量索引库；压缩 12.77 MiB；5 个分包；43 个文件 | [`MANIFEST`](manifests/archive-delta-2026.11.30-2026.12.06/MANIFEST.json) |
| **多平台归档** (`archive`) | 增量 [`archive-delta-2026.12.06-2026.12.13`](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.12.06-2026.12.13) | 2026-12-06 ~ 2026-12-13 | 时间段新增或更新的发布内容与增量索引库；压缩 2.22 MiB；5 个分包；73 个文件 | [`MANIFEST`](manifests/archive-delta-2026.12.06-2026.12.13/MANIFEST.json) |
| **多平台归档** (`archive`) | 增量 [`archive-delta-2026.12.04-2026.12.19`](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.12.04-2026.12.19) | 2026-12-04 ~ 2026-12-19 | 时间段新增或更新的发布内容与增量索引库；压缩 2.18 MiB；6 个分包；800 个文件 | [`MANIFEST`](manifests/archive-delta-2026.12.04-2026.12.19/MANIFEST.json) |
| **润色精校** (`polished`) | 基线 [`polished-base-2017.12.14-2026.11.26-r4`](https://github.com/chosenecho/weimingzi_archive/releases/tag/polished-base-2017.12.14-2026.11.26-r4) | 2017-12-14 ~ 2026-11-26 | 1,797 条视频、2,088 个分P、24,106,964 字；压缩 24.01 MiB；3 个分包；1,798 个文件 | [`polished_bili`](catalog/polished_bili_23191782.csv) · [`polished_yt`](catalog/polished_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/polished-base-2017.12.14-2026.11.26-r4/MANIFEST.json) |

> 累计覆盖（基线 + 增量）：ASR 转录共 **2,089 条记录、1,690.58h、2,089 份 `.txt`、2,089 份 `.srt`、1,984 份词级 `.json`**（`2017-12-14 ~ 2026-12-13`）；多平台归档共 **1,800 条视频、2,806 条动态、71 篇专栏、217,394 条精选评论、1,502 份平台 `.srt`、4,171 张图片/封面**（`2017-12-14 ~ 2026-12-19`）；润色精校共 **1,797 条视频、2,088 个分P、24,106,964 字**（`2017-12-14 ~ 2026-11-26`）。完整统计见 [`catalog/stats.json`](catalog/stats.json)。
<!-- AUTO_SNAPSHOT_TABLE_END -->

## 下载选项（`--preset`）与本地文件夹说明

| `--preset` 选项 | 会下载什么 | 适合谁 |
| --- | --- | --- |
| `light`（默认） | 纯文本、字幕、排版好的 Markdown、本地搜索库 | **大多数人推荐这个**，日常阅读和搜关键词够用 |
| `media` | `light` 的全部内容 + 动态/专栏/视频配图与封面原图 | 需要看原图、封面的情况 |
| `raw` | `light` 的全部内容 + 逐字时间轴 `.json`、原始评论和平台字幕 | 做文本处理或二次分析 |
| `full` | 以上所有内容全部下载 | 完整本地备份 |
| `db` | 只下载 3 个 SQLite 数据库 | 只想查库搜关键词 |

下载完成后，所有内容都会放在项目根目录的 `data/` 文件夹下（不会影响 Git 记录）：

```text
data/
├── db/                  # 本地搜索与索引数据库
├── transcripts/         # 语音转文字 .txt、.srt 字幕、逐字时间轴 .json
├── polished/            # 整理排版好的 Markdown 阅读稿
└── archive/             # 视频、动态、专栏 Markdown 与配图/封面
```

## 相关文档

- [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md) / [`LICENSE`](LICENSE)：内容权利归属说明与代码开源协议
- [项目职责与验收标准](docs/PRD.md)
- [归档架构与数据布局](docs/ARCHITECTURE.md)
- [维护手册与回归验证](docs/MAINTENANCE.md)

## English Overview

**weimingzi_archive** collects public video transcripts, subtitles, posts, articles, and selected comments from creator **Weimingzi** (未明子, Bilibili [`UID 23191782`](https://space.bilibili.com/23191782) / YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)).

- **What's inside**: Proofread Markdown transcripts (`polished`, ~24.1M CJK chars), ASR `.txt` / `.srt` / word-level `.json` transcripts (`asr`, ~1,690h), and multi-platform metadata, comments (~217k), images, and a local SQLite FTS5 search database (`archive`). No `.mp4`/`.mkv`/`.m4a` video or audio binaries are hosted.
- **How to use**: Browse the CSV indexes directly on GitHub under [`catalog/`](catalog/), or run `python scripts/restore.py --preset light` (Python 3.10+ standard library only) to download and verify local copies.
- **Disclaimer**: Scripts and docs are MIT-licensed; archived content belongs to its original rights holders. **Using this project for derivative works grants no authorization from anyone.** See [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md) for details.
