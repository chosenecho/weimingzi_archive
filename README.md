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
- **动态、专栏、视频信息与评论（`archive-v2`）**：B 站与 YouTube 的视频清单、动态、专栏、精选评论，以及配图、封面、独立文件和本地搜索目录。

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

首次恢复 `archive-v2` 或更换基线时，请使用空目录。如果默认目录 `data/archive-v2/` 已有旧库，请保留旧库，给恢复命令加上 `--dest ./data/current-archive`，搜索时也使用这个新路径。只有同一基线的增量可以合并到已有目录。

只要电脑上装了 **Python 3.10 及以上版本**就能用（不需要额外安装任何第三方库）：

```bash
git clone https://github.com/chosenecho/weimingzi_archive.git
cd weimingzi_archive

# 先看看当前归档基线和增量
python scripts/restore_archive_v2.py --list

# 下载并恢复当前 archive 归档
python scripts/restore_archive_v2.py

# 文字稿和 ASR 继续使用原入口
python scripts/restore.py --modules polished asr --preset light
```

下载后可搜索正文和视频章节标题。全文检索至少输入 3 个字。输入“开场”等一两个字的短词时，只在视频简介和章节标题中查找。

```bash
python scripts/archive_v2.py search data/archive-v2 黑格尔 --limit 5
python scripts/archive_v2.py search data/archive-v2 开场
```

将查询结果中的视频 `item_key`（含分 P 后缀）代入下面的命令，读取最新的完整元数据。公开库只返回脱敏后的文件。旧库首次使用章节检索前，可在本地副本上运行一次 `reindex-videos`。

```bash
python scripts/archive_v2.py metadata data/archive-v2 "<作品ID>"
python scripts/archive_v2.py reindex-videos data/archive-v2
```

如果只想下其中一部分，可以按需要挑着下：

```bash
# 只下整理好的阅读版文字稿（推荐普通阅读用这个，体积最小）
python scripts/restore.py --modules polished --preset light

# 只下语音转文字（.txt 和 .srt 字幕）
python scripts/restore.py --modules asr --preset light

# 只下动态/专栏/视频归档
python scripts/restore_archive_v2.py

# 只恢复到某个 archive-v2 版本，或从本地发布目录恢复
python scripts/restore_archive_v2.py --tag "从列表选择的标签" --dest ./data/selected-archive
python scripts/restore_archive_v2.py --release-dir ./archive-v2-base --release-dir ./archive-v2-delta --dest ./data/local-archive
```

## 当前收录进度

旧链资产仅供历史查询。当前归档入口读取 [`catalog/archive-v2-releases.json`](catalog/archive-v2-releases.json)，按基线、父版本和序号依次下载更新；`asr`、`polished` 仍读取 [`catalog/releases.json`](catalog/releases.json)。

<!-- AUTO_SNAPSHOT_TABLE_START -->
| 发布流 | 类型与版本 | 时间跨度 | 覆盖内容 | 在线目录与账本 |
| --- | --- | --- | --- | --- |
| **ASR 转录** (`asr`) | 基线 [`asr-base-2017.12.14-2026.11.26`](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-base-2017.12.14-2026.11.26) | 2017-12-14 ~ 2026-11-26 | 2,088 条记录、1,690.18h、2,088 份 `.txt`、2,088 份 `.srt`、1,983 份词级 `.json`；压缩 475.86 MiB；8 个分包；6,160 个文件 | [`asr_bili`](catalog/asr_bili_23191782.csv) · [`asr_yt`](catalog/asr_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/asr-base-2017.12.14-2026.11.26/MANIFEST.json) |
| **ASR 转录** (`asr`) | 增量 [`asr-delta-2026.12.13-2026.12.13`](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-delta-2026.12.13-2026.12.13) | 2026-12-13 ~ 2026-12-13 | 时间段新增或更新的发布内容与增量索引库；压缩 111.60 KiB；3 个分包；4 个文件 | [`MANIFEST`](manifests/asr-delta-2026.12.13-2026.12.13/MANIFEST.json) |
| **ASR 转录** (`asr`) | 增量 [`asr-delta-2026.12.21-2026.12.21`](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-delta-2026.12.21-2026.12.21) | 2026-12-21 ~ 2026-12-21 | 时间段新增或更新的发布内容与增量索引库；压缩 219.49 KiB；3 个分包；4 个文件 | [`MANIFEST`](manifests/asr-delta-2026.12.21-2026.12.21/MANIFEST.json) |
| **多平台归档** (`archive-v2`) | [当前基线与增量](catalog/archive-v2-releases.json) | 见发布索引 | 账号资料、视频信息、动态、专栏、评论和配图 | `python scripts/restore_archive_v2.py --list` |
| **润色精校** (`polished`) | 基线 [`polished-base-2017.12.14-2026.11.26-r4`](https://github.com/chosenecho/weimingzi_archive/releases/tag/polished-base-2017.12.14-2026.11.26-r4) | 2017-12-14 ~ 2026-11-26 | 1,797 条视频、2,088 个分P、24,106,964 字；压缩 24.01 MiB；3 个分包；1,798 个文件 | [`polished_bili`](catalog/polished_bili_23191782.csv) · [`polished_yt`](catalog/polished_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/polished-base-2017.12.14-2026.11.26-r4/MANIFEST.json) |

> 累计覆盖（基线 + 增量）：ASR 转录共 **2,090 条记录、1,691.29h、2,090 份 `.txt`、2,090 份 `.srt`、1,985 份词级 `.json`**（`2017-12-14 ~ 2026-12-21`）；润色精校共 **1,797 条视频、2,088 个分P、24,106,964 字**（`2017-12-14 ~ 2026-11-26`）。完整统计见 [`catalog/stats.json`](catalog/stats.json)。
<!-- AUTO_SNAPSHOT_TABLE_END -->

## 下载选项（`--preset`）与本地文件夹说明

下表适用于 `scripts/restore.py` 管理的 ASR 和 polished。`archive-v2` 使用独立入口和完整版本链。

| `--preset` 选项 | 会下载什么 | 适合谁 |
| --- | --- | --- |
| `light`（默认） | 纯文本、字幕、排版好的 Markdown、本地搜索库 | **大多数人推荐这个**，日常阅读和搜关键词够用 |
| `media` | `light` 的全部内容 + 所选模块提供的图片 | 动态、专栏配图与封面请用 `archive-v2` 恢复 |
| `raw` | `light` 的全部内容 + ASR 逐字时间轴 `.json` | 做文本处理或二次分析 |
| `full` | 以上所有内容全部下载 | 完整本地备份 |
| `db` | 只下载所选模块的 SQLite 数据库 | 只想查库搜关键词 |

下载完成后，所有内容都会放在项目根目录的 `data/` 文件夹下（不会影响 Git 记录）：

```text
data/
├── db/                  # 本地搜索与索引数据库
├── transcripts/         # 语音转文字 .txt、.srt 字幕、逐字时间轴 .json
├── polished/            # 整理排版好的 Markdown 阅读稿
└── archive-v2/          # archive-v2 当前内容、历史版本和 SQLite 检索目录
```

## 相关文档

- [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md) / [`LICENSE`](LICENSE)：内容权利归属说明与代码开源协议
- [项目职责与验收标准](docs/PRD.md)
- [归档架构与数据布局](docs/ARCHITECTURE.md)
- [维护手册与回归验证](docs/MAINTENANCE.md)

## English Overview

**weimingzi_archive** collects public video transcripts, subtitles, posts, articles, and selected comments from creator **Weimingzi** (未明子, Bilibili [`UID 23191782`](https://space.bilibili.com/23191782) / YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)).

- **What's inside**: Proofread Markdown transcripts (`polished`, ~24.1M CJK chars), ASR `.txt` / `.srt` / word-level `.json` transcripts (`asr`, ~1,690h), and multi-platform metadata, comments, images, independent files, and a local SQLite FTS5 search catalogue (`archive-v2`). No `.mp4`/`.mkv`/`.m4a` video or audio binaries are hosted.
- **How to use**: Browse the CSV indexes directly on GitHub under [`catalog/`](catalog/). Use `python scripts/restore_archive_v2.py` for `archive-v2` (use an empty destination with `--dest` when switching baselines), or `python scripts/restore.py --modules polished asr --preset light` for transcripts (Python 3.10+ standard library only).
- **Disclaimer**: Scripts and docs are MIT-licensed; archived content belongs to its original rights holders. **Using this project for derivative works grants no authorization from anyone.** See [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md) for details.
