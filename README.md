# weimingzi_archive

创作者 **未明子**（B 站 [`UID 23191782`](https://space.bilibili.com/23191782) / YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)）公开内容与语音转录的结构化归档。主分支只保留轻量目录、校验账本和脚本，大体积归档包托管在 [GitHub Releases](https://github.com/chosenecho/weimingzi_archive/releases)。

- **包含**：脱敏后的 ASR `.txt`/`.srt`/词级 `.json`、润色精校 `# 标题` Markdown、多平台图文归档与 21.7 万条精选评论、以及支持 FTS5 全文检索的本地 SQLite 库（附 `SHA256SUMS.txt` 与断点续传）。
- **不包含**：原始 `.mp4` 视频实体与中间音频文件。
- **许可边界**：脚本与文档采用 [MIT License](LICENSE)；归档语料与媒体权利归原权利人，见 [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md)。

## 快速还原

需要 **Python 3.9+**，仅依赖标准库（无需安装第三方包或 `gh` CLI）。

```bash
git clone https://github.com/chosenecho/weimingzi_archive.git
cd weimingzi_archive

# 1. 查看最新全量 + 增量包与体积（不下载）
python scripts/restore.py --preset full --list

# 2. 一键还原三流全量 + 最新增量轻量包（约 369 MiB，自动合并 SQLite 增量库）
python scripts/restore.py --preset light
```

还原完成后可直接查询本地 FTS5 全文索引（`trigram` 分词，检索词需 ≥ 3 字）：

```bash
python -c "import sqlite3; c=sqlite3.connect('data/db/biliyt.db'); print(c.execute(\"SELECT kind, published_at, display_title FROM search_fts WHERE search_fts MATCH '黑格尔' LIMIT 5\").fetchall())"
```

按需下载示例：

```bash
# 只下润色精校 Markdown + polished.db
python scripts/restore.py --modules polished --preset light

# 只下 ASR 语音转录（light / full）
python scripts/restore.py --modules asr --preset light

# 只下多平台归档图文（含原图与封面）
python scripts/restore.py --modules archive --preset media

# 按指定标签、分组或离线目录还原
python scripts/restore.py --tag archive-base-2017.12.14-2026.11.27 --preset media --groups yt_wujixuanshi
python scripts/restore.py --src-dir ./downloaded_release --preset light
```

## 当前快照与增量包

三条流水线统一采用 `<stream>-<base|delta>-YYYY.MM.DD-YYYY.MM.DD` 标签；`restore.py` 按 [`catalog/releases.json`](catalog/releases.json) 依次还原基线并叠加增量与合并 SQLite：

<!-- AUTO_SNAPSHOT_TABLE_START -->
| 发布流 | 类型与版本 | 时间跨度 | 覆盖内容 | 在线目录与账本 |
| --- | --- | --- | --- | --- |
| **ASR 转录** (`asr`) | 基线 [`asr-base-2017.12.14-2026.07.17`](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-base-2017.12.14-2026.07.17) | 2017-12-14 ~ 2026-07-17 | B 站 1,980 条 / 1,530.03h + YouTube 105 条 / 154.29h（共 2,084 组 `.txt`/`.srt`、1,979 份词级 `.json`、`asr_pipeline.db`） | [`asr_bili`](catalog/asr_bili_23191782.csv) · [`asr_yt`](catalog/asr_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/asr-base-2017.12.14-2026.07.17/MANIFEST.json) |
| **ASR 转录** (`asr`) | 增量 [`asr-delta-2026.08.02-2026.11.26`](https://github.com/chosenecho/weimingzi_archive/releases/tag/asr-delta-2026.08.02-2026.11.26) | 2026-08-02 ~ 2026-11-26 | 时间段新增语音转录产物与脱敏增量库（压缩 1.64 MiB） | [`MANIFEST`](manifests/asr-delta-2026.08.02-2026.11.26/MANIFEST.json) |
| **多平台归档** (`archive`) | 基线 [`archive-base-2017.12.14-2026.11.27`](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-base-2017.12.14-2026.11.27) | 2017-12-14 ~ 2026-11-27 | 视频元数据 1,797（B 站 1,691 + YT 106）、动态 2,773、专栏 71、精选评论 216,882、平台自带 `.srt` 1,905、图片/封面 4,525、`biliyt.db` | [`videos_bili`](catalog/videos_bili_23191782.csv) · [`videos_yt`](catalog/videos_yt_wujixuanshi.csv) · [`dynamics`](catalog/dynamics_bili_23191782.csv) · [`articles`](catalog/articles_bili_23191782.csv) · [`MANIFEST`](manifests/archive-base-2017.12.14-2026.11.27/MANIFEST.json) |
| **多平台归档** (`archive`) | 增量 [`archive-delta-2026.11.24-2026.11.27`](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.11.24-2026.11.27) | 2026-11-24 ~ 2026-11-27 | 时间段新增视频/动态/专栏/评论与增量 FTS5 库（压缩 712.05 KiB） | [`MANIFEST`](manifests/archive-delta-2026.11.24-2026.11.27/MANIFEST.json) |
| **润色精校** (`polished`) | 基线 [`polished-base-2017.12.14-2026.11.26`](https://github.com/chosenecho/weimingzi_archive/releases/tag/polished-base-2017.12.14-2026.11.26) | 2017-12-14 ~ 2026-11-26 | B 站 1,982 篇 + YouTube 105 篇（共 2,087 份 `# 标题` Markdown 成稿 / 23,806,304 字、`polished.db`） | [`polished_bili`](catalog/polished_bili_23191782.csv) · [`polished_yt`](catalog/polished_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/polished-base-2017.12.14-2026.11.26/MANIFEST.json) |

> 累计覆盖（基线 + 增量）：ASR 共 **2,088 条 / 1,690.18h**（`2017-12-14 ~ 2026-11-26`）；多平台归档共 **1,799 条视频、2,776 条动态、71 篇专栏、216,971 条精选评论**；润色精校共 **2,087 份 Markdown（2,088 条记录 / 23,806,304 字）**（`2017-12-14 ~ 2026-11-26`）。完整统计见 [`catalog/stats.json`](catalog/stats.json)。
<!-- AUTO_SNAPSHOT_TABLE_END -->

## 下载分级（`--preset`）

| `--preset` | `asr` | `archive` | `polished` |
| --- | --- | --- | --- |
| `light`（默认） | `.txt` + `.srt` + `asr_pipeline.db` | 可读 Markdown + `biliyt.db` | `# 标题` Markdown + `polished.db` |
| `media` | 同 `light` | `light` + 原图与封面 | 同 `light` |
| `raw` | `light` + 词级时间戳 `.json` | `light` + 原始元信息/评论 `.json` + 平台 `.srt` | 同 `light` |
| `full` | 全部 ASR 分包 | 全部归档分包 | 全部润色分包 |
| `db` | 仅 `asr_pipeline.db` | 仅 `biliyt.db` | 仅 `polished.db` |

## 文档与测试

- [`docs/LAYOUT.md`](docs/LAYOUT.md)：目录结构、分包约定与 SQLite 表说明
- [`docs/MAINTENANCE.md`](docs/MAINTENANCE.md)：基线打包、每周增量与发版流程
- [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md) / [`LICENSE`](LICENSE)：权利与许可

```bash
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
```
