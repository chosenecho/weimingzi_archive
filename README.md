# weimingzi_archive — 未明子公开内容与语音逐字稿归档

创作者 **未明子**（`weimingzi` / `wujixuanshi`，B 站 [`UID 23191782`](https://space.bilibili.com/23191782) / YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)）公开视频语音转文字（ASR 逐字稿与字幕）、文本润色文稿、动态专栏与评论的结构化归档与本地全文检索知识库。

仓库采用 **「轻量 Git 索引 + GitHub Releases 分卷」** 架构：主分支仅保存可在线浏览的 CSV 全集目录、内容统计、校验清单（`MANIFEST.json` / `SHA256SUMS.txt`）与纯 Python 标准库还原脚本；大体积文本、图文与 SQLite 全文检索库托管在 [GitHub Releases](https://github.com/chosenecho/weimingzi_archive/releases)，支持按模块与体积分级下载、SHA-256 校验、断点续传以及增量合并。

> [!WARNING]
> **免责声明与二创警告**：**使用该项目二创，不获得任何人的授权。**
>
> - 本项目仅用于公开内容的结构化归档、检索与研究索引，仓库中的 [MIT License](LICENSE) 仅适用于原创脚本与项目说明文档，不涵盖归档语料及媒体资源（详见 [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md)）。
> - **使用该项目二创，不获得任何人的授权**（包括但不限于原权利人、第三方素材权利人、原始发布平台及本项目维护者）。任何基于本项目内容的二次创作、改编、剪辑、转载、分发、商用或模型训练，均需使用者自行判断合规性并另行向对应权利人取得授权。
> - 因使用本项目归档内容进行二创或衍生使用而产生的一切法律风险、侵权纠纷及平台处罚，均由使用者自行承担；本项目及维护者不作任何授权保证，亦不承担任何连带责任。

## 项目特点与收录范围

本项目按三条独立数据流组织与发布，覆盖 2017 年底以来的跨平台公开内容：

- **ASR 语音转录与逐字稿（`asr`）**：基于 `qwen3-asr` 流水线生成的纯文本 `.txt`、时间轴字幕 `.srt`、词级时间戳 `.json` 及脱敏状态库 `asr_pipeline.db`（累计 2,088 条记录、约 1,690.18 小时音频）。
- **多平台图文与评论归档（`archive`）**：收录视频、动态、专栏的可读 Markdown 文稿、原始元数据与 21.7 万条精选评论 `.json`、平台原生字幕 `.srt`、配图与封面原图，以及内置 SQLite FTS5 全文检索（`trigram` 分词）的 `biliyt.db`。
- **润色精校文稿（`polished`）**：在 ASR 逐字稿基础上进行断句、纠错与结构化整理，输出 `# 标题` Markdown（1,797 条视频、2,088 个分P、约 2,411 万字）与索引库 `polished.db`。
- **免下载在线目录浏览**：无需克隆大包，直接在 GitHub 即可检索 [`catalog/`](catalog/) 下的全集 CSV 目录与 [`catalog/stats.json`](catalog/stats.json) 统计数据。
- **隐私与文件边界**：**不包含**原始 `.mp4` / `.mkv` / `.m4a` 等音视频实体；所有公开导出数据与 SQLite 库均已剥离本机路径、Cookie/密钥、私有服务地址及任务运行日志（`sync_runs`）。
- **零外部依赖还原**：仅需 **Python 3.9+** 标准库即可完成下载、校验、解压与增量数据库合并，无需安装第三方包或 `gh` CLI。

## 在线目录索引（免下载检索）

可直接点击以下 CSV 目录在线检索历史视频标题、发布时间、BV 号 / YouTube ID 与文本索引：

| 内容类别 | B 站（`bili_23191782`） | YouTube（`yt_wujixuanshi`） |
| --- | --- | --- |
| **视频元数据目录** | [`videos_bili_23191782.csv`](catalog/videos_bili_23191782.csv) | [`videos_yt_wujixuanshi.csv`](catalog/videos_yt_wujixuanshi.csv) |
| **ASR 语音逐字稿目录** | [`asr_bili_23191782.csv`](catalog/asr_bili_23191782.csv) | [`asr_yt_wujixuanshi.csv`](catalog/asr_yt_wujixuanshi.csv) |
| **润色精校文稿目录** | [`polished_bili_23191782.csv`](catalog/polished_bili_23191782.csv) | [`polished_yt_wujixuanshi.csv`](catalog/polished_yt_wujixuanshi.csv) |
| **动态与专栏目录** | [`dynamics_bili_23191782.csv`](catalog/dynamics_bili_23191782.csv) · [`articles_bili_23191782.csv`](catalog/articles_bili_23191782.csv) | — |

## 快速还原与检索

### 1. 一键还原

```bash
git clone https://github.com/chosenecho/weimingzi_archive.git
cd weimingzi_archive

# 查看最新基线 + 增量包清单与体积（仅列出，不下载）
python scripts/restore.py --preset full --list

# 一键还原三流轻量包（默认 light：文本 / 字幕 / Markdown / SQLite 库，并自动合并增量）
python scripts/restore.py --preset light
```

### 2. 本地 FTS5 全文检索

还原完成后，可直接对 `data/db/biliyt.db` 发起本地全文搜索（采用 SQLite FTS5 `trigram` 分词，检索词需 ≥ 3 字）：

```bash
python -c "import sqlite3; c=sqlite3.connect('data/db/biliyt.db'); print(c.execute(\"SELECT kind, published_at, display_title FROM search_fts WHERE search_fts MATCH '黑格尔' LIMIT 5\").fetchall())"
```

### 3. 按需下载与离线恢复

```bash
# 只下载润色精校 Markdown + polished.db
python scripts/restore.py --modules polished --preset light

# 只下载 ASR 语音转录（可选 light / raw / full）
python scripts/restore.py --modules asr --preset light

# 只下载多平台归档图文（含原图与封面）
python scripts/restore.py --modules archive --preset media

# 按指定标签、创作者分组或本地离线目录还原
python scripts/restore.py --tag archive-base-2017.12.14-2026.11.27-r2 --preset media --groups yt_wujixuanshi
python scripts/restore.py --src-dir ./downloaded_release --preset light
```

## 当前快照与增量包

三条流水线统一采用 `<stream>-<base|delta>-YYYY.MM.DD-YYYY.MM.DD` 标签；`restore.py` 按 [`catalog/releases.json`](catalog/releases.json) 依次还原基线并叠加增量与合并 SQLite：

<!-- AUTO_SNAPSHOT_TABLE_START -->
| 发布流 | 类型与版本 | 时间跨度 | 覆盖内容 | 在线目录与账本 |
| --- | --- | --- | --- | --- |
| **ASR 转录** (`asr`) | 基线 [`asr-base-2017.12.14-2026.11.26`](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-base-2017.12.14-2026.11.26) | 2017-12-14 ~ 2026-11-26 | 2,088 条记录、1,690.18h、2,088 份 `.txt`、2,088 份 `.srt`、1,983 份词级 `.json`；压缩 475.86 MiB；8 个分包；6,160 个文件 | [`asr_bili`](catalog/asr_bili_23191782.csv) · [`asr_yt`](catalog/asr_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/asr-base-2017.12.14-2026.11.26/MANIFEST.json) |
| **多平台归档** (`archive`) | 基线 [`archive-base-2017.12.14-2026.11.27-r2`](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-base-2017.12.14-2026.11.27-r2) | 2017-12-14 ~ 2026-11-27 | 1,799 条视频、2,776 条动态、71 篇专栏、216,971 条精选评论、1,906 份平台 `.srt`、4,527 张图片/封面；压缩 1.20 GiB；12 个分包；23,375 个文件 | [`videos_bili`](catalog/videos_bili_23191782.csv) · [`videos_yt`](catalog/videos_yt_wujixuanshi.csv) · [`dynamics`](catalog/dynamics_bili_23191782.csv) · [`articles`](catalog/articles_bili_23191782.csv) · [`MANIFEST`](manifests/archive-base-2017.12.14-2026.11.27-r2/MANIFEST.json) |
| **多平台归档** (`archive`) | 增量 [`archive-delta-2026.11.30-2026.12.06`](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.11.30-2026.12.06) | 2026-11-30 ~ 2026-12-06 | 时间段新增或更新的发布内容与增量索引库；压缩 12.77 MiB；5 个分包；43 个文件 | [`MANIFEST`](manifests/archive-delta-2026.11.30-2026.12.06/MANIFEST.json) |
| **润色精校** (`polished`) | 基线 [`polished-base-2017.12.14-2026.11.26-r4`](https://github.com/chosenecho/weimingzi_archive/releases/tag/polished-base-2017.12.14-2026.11.26-r4) | 2017-12-14 ~ 2026-11-26 | 1,797 条视频、2,088 个分P、24,106,964 字；压缩 24.01 MiB；3 个分包；1,798 个文件 | [`polished_bili`](catalog/polished_bili_23191782.csv) · [`polished_yt`](catalog/polished_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/polished-base-2017.12.14-2026.11.26-r4/MANIFEST.json) |

> 累计覆盖（基线 + 增量）：ASR 转录共 **2,088 条记录、1,690.18h、2,088 份 `.txt`、2,088 份 `.srt`、1,983 份词级 `.json`**（`2017-12-14 ~ 2026-11-26`）；多平台归档共 **1,799 条视频、2,784 条动态、71 篇专栏、217,010 条精选评论、1,501 份平台 `.srt`、4,161 张图片/封面**（`2017-12-14 ~ 2026-12-06`）；润色精校共 **1,797 条视频、2,088 个分P、24,106,964 字**（`2017-12-14 ~ 2026-11-26`）。完整统计见 [`catalog/stats.json`](catalog/stats.json)。
<!-- AUTO_SNAPSHOT_TABLE_END -->

## 下载分级（`--preset`）与还原目录

| `--preset` | `asr` | `archive` | `polished` |
| --- | --- | --- | --- |
| `light`（默认） | `.txt` + `.srt` + `asr_pipeline.db` | 可读 Markdown + `biliyt.db` | `# 标题` Markdown + `polished.db` |
| `media` | 同 `light` | `light` + 原图与封面 | 同 `light` |
| `raw` | `light` + 词级时间戳 `.json` | `light` + 原始元信息/评论 `.json` + 平台 `.srt` | 同 `light` |
| `full` | 全部 ASR 分包 | 全部归档分包 | 全部润色分包 |
| `db` | 仅 `asr_pipeline.db` | 仅 `biliyt.db` | 仅 `polished.db` |

还原后的数据默认输出至仓库根目录下的 `data/`（已被 `.gitignore` 忽略）：

```text
data/
├── db/                  # asr_pipeline.db / biliyt.db / polished.db（含自动合并后的增量）
├── transcripts/         # ASR .txt / .srt / 词级 .json（按 bili_23191782、yt_wujixuanshi 分组）
├── polished/            # 润色精校 # 标题 Markdown
└── archive/             # 多平台可读 Markdown、原始元数据/评论、配图与封面
```

## 文档、权利与测试

- [`docs/LAYOUT.md`](docs/LAYOUT.md)：目录结构、分包约定与 SQLite 表结构说明
- [`docs/MAINTENANCE.md`](docs/MAINTENANCE.md)：基线打包、每周增量与发版流程
- [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md) / [`LICENSE`](LICENSE)：内容权利边界与仓库代码 MIT 许可

```bash
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
```

## English Overview

**weimingzi_archive** is a structured public content archive and searchable index for creator **Weimingzi** (未明子, Bilibili [`UID 23191782`](https://space.bilibili.com/23191782) / YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)).

- **Three Release Streams**: `asr` (`.txt` / `.srt` subtitles / word-level `.json` transcripts, ~1,690h), `archive` (videos, posts, articles, ~217k comments, images, and FTS5 trigram full-text search SQLite DB `biliyt.db`), and `polished` (cleaned `# Title` Markdown transcripts, ~24.1M CJK characters).
- **Lightweight Git + Releases Storage**: Git stores only searchable CSV catalogs, `MANIFEST.json` / `SHA256SUMS.txt` checksums, and Python 3.9+ standard-library restore scripts (`scripts/restore.py`). No raw `.mp4`/`.mkv`/`.m4a` media binaries are included.
- **Disclaimer**: Scripts and original docs are MIT-licensed; archived content remains the property of its original rights holders. **Using this project for derivative works grants no authorization from anyone.** See [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md) for details.
