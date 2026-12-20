# AGENTS.md — weimingzi_archive

本项目只归档上游成果。采集、音视频获取、转写和润色由上游负责。职责和验收标准见 [PRD](docs/PRD.md)。

## 开发与维护

- 使用 Python 3.10+ 标准库，仅发布 GitHub Releases 时需要 `gh` CLI。
- 模块职责、数据布局和发布链见[归档架构](docs/ARCHITECTURE.md)。打包、发布、中断恢复和历史回归检查见[维护手册](docs/MAINTENANCE.md)。`archive` 格式 2 的迁移边界见[迁移方案](docs/ARCHIVE_MIGRATION.md)和[开发计划](docs/ARCHIVE_MIGRATION_PLAN.md)。
- 测试使用隔离目录，保护上游原件、本地归档和维护状态。未经授权不得发布、删除或替换正式资产。

## 数据保护

- `catalog/`、`manifests/`、SQLite 数据库和发布资产中的归档主体仅限 `bili_23191782`、`yt_wujixuanshi`。
- 按平台、视频及分 P 标识关联资料，不凭标题去重。不得自行补写缺失内容或用润色稿覆盖原始转写。
- 公开导出须清除本地路径（如 `C:\`、`D:\`、`/opt/`）、凭据、Cookie、内部地址（如 `modal.run`、`localhost`）及 `sync_runs` 等运行记录。检查数据库、清单和包内文件。
- 禁止打包音视频文件（如 `.mp4`、`.mkv`、`.m4a`）。禁止将 `data/`、`release_dist/`、`.state/`、`*.tar.gz`、`*.db` 或未脱敏快照提交到 Git。

## 发布与兼容

- `archive-v2`、`asr`、`polished` 是当前三条发布链。ASR、polished 标签格式为 `<stream>-<base|delta>-YYYY.MM.DD-YYYY.MM.DD[-rN]`；`archive-v2` 使用 `archive-v2-<base|delta>-*`。
- `scripts/archive_v2/` 是正式 `archive-v2` 链。旧 `archive` 发布入口、恢复分支和一次性迁移程序已经删除；不得恢复或包装旧实现。旧 Release、标签、清单和备份只保留历史查询价值，不进入日常发布与恢复。
- `scripts/publish_archive_v2.py` 是生产增量入口。先入私有库并从公开工作库打包，再上传 Release、核对远端摘要、更新 `catalog/archive-v2-releases.json` 和 `manifests/<tag>/`，最后提交并推送 Git。中断后复用 `pending.json` 指向的同标签和包继续，不得另开标签重发。
- 新基线按 450 MiB 原始数据目标分段，单个资产不得超过 2 GiB。大文件按偏移拆分并在恢复后核对整文件摘要。公开分发包不得包含私有路径、凭据、运行记录或私有到公开的哈希映射。
- `catalog/releases.json` 固定清单 SHA-256、基线、父版本及序号。兼容读取 v1 清单。新发布使用 v2，附 `MANIFEST.json`、`SHA256SUMS.txt` 和 `CHANGES.jsonl`。
- 大型数据层默认按 450 MB 原始数据量分包，单个发布资产不得超过 2 GiB。
- 保留 `restore.py` 的 HTTP Range 续传及解压保护。Python 3.12+ 使用 `filter="data"`，旧版本保留路径穿越和符号链接检查。
- 历史基线曾因标题含句点而截断文件名，影响 `BV19h411Y7bv_p1`、`BV19h411Y7bv_p2` 及另五个标题。`asr-delta-2021.01.22-2024.09.30` 和 `polished-delta-2021.01.22-2024.09.30` 已修复。合并增量时仅清理已被替换且不再被引用的旧文件。
- `search_fts` 使用 SQLite FTS5 `trigram`，少于三个字符的全文查询无匹配结果。

## 验证

修改 Python 代码后运行以下命令。

```powershell
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
```

修改 `archive-v2` 格式时还要运行 `python -m unittest tests.test_archive_v2 tests.test_archive_v2_release tests.test_archive_v2_publish -v`。真实资料验证只写入 `.state/`，区分单元测试、真实恢复和正式发布结果。未登记的目录对象只能报告和隔离，不能静默删除。输出或标签需要变更时同步迁移方案、开发计划和验收记录。

按改动范围补验白名单与脱敏、文件关联、发布链、历史资产保留、全新恢复及重复合并。交付时区分自动化测试、真实数据验证和正式发布验证，说明未验证项。
