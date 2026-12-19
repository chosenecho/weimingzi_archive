# AGENTS.md — weimingzi_archive

本项目只归档上游成果。采集、音视频获取、转写和润色由上游负责。职责和验收标准见 [PRD](docs/PRD.md)。

## 开发与维护

- 使用 Python 3.10+ 标准库，仅发布 GitHub Releases 时需要 `gh` CLI。
- 模块职责、数据布局和发布链见[归档架构](docs/ARCHITECTURE.md)。打包、发布、中断恢复和历史回归检查见[维护手册](docs/MAINTENANCE.md)。
- 测试使用隔离目录，保护上游原件、本地归档和维护状态。未经授权不得发布、删除或替换正式资产。

## 数据保护

- `catalog/`、`manifests/`、SQLite 数据库和发布资产中的归档主体仅限 `bili_23191782`、`yt_wujixuanshi`。
- 按平台、视频及分 P 标识关联资料，不凭标题去重。不得自行补写缺失内容或用润色稿覆盖原始转写。
- 公开导出须清除本地路径（如 `C:\`、`D:\`、`/opt/`）、凭据、Cookie、内部地址（如 `modal.run`、`localhost`）及 `sync_runs` 等运行记录。检查数据库、清单和包内文件。
- 禁止打包音视频文件（如 `.mp4`、`.mkv`、`.m4a`）。禁止将 `data/`、`release_dist/`、`.state/`、`*.tar.gz`、`*.db` 或未脱敏快照提交到 Git。

## 发布与兼容

- `archive`、`asr`、`polished` 各自维护发布链。标签格式为 `<stream>-<base|delta>-YYYY.MM.DD-YYYY.MM.DD[-rN]`。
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

按改动范围补验白名单与脱敏、文件关联、发布链、历史兼容、全新恢复及重复合并。交付时区分自动化测试、真实数据验证和正式发布验证，说明未验证项。
