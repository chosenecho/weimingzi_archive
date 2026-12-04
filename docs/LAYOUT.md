# 目录与数据结构

## 1. Git 仓库目录

主分支只提交轻量索引、校验账本、脚本与文档：

```text
weimingzi_archive/
├── README.md                     # 入口与快速还原
├── AGENTS.md                     # Agent 协作约束
├── CONTENT-RIGHTS.md / LICENSE   # 权利边界与 MIT 许可
├── catalog/
│   ├── stats.json                # 累计统计事实源
│   ├── releases.json             # 三流恢复链与 manifest SHA-256
│   ├── items_{asr,archive,polished}.jsonl  # 已发布实体指纹索引
│   └── *.csv                     # 可在线检索的 CSV 目录
├── manifests/<tag>/              # MANIFEST.json、SHA256SUMS.txt、CHANGES.jsonl
├── scripts/
│   ├── archive_common.py         # 常量、manifest/索引校验、确定性 tar 打包
│   ├── export_policy.py          # 白名单过滤、脱敏与 SQLite 导出
│   ├── entity_index.py           # 内容规范化与实体指纹索引
│   ├── source_snapshot.py        # 只读 SQLite 备份与脱敏文件快照
│   ├── release_metadata.py       # catalog、stats 与 README 摘要更新
│   ├── publish_state.py          # GitHub Release 上传与 Git 元数据提交
│   ├── polished_export.py        # 润色 Markdown 渲染与输入准备
│   ├── polished_delta.py         # 润色流增量检测与打包
│   ├── package_{asr,archive,polished}.py  # 三流基线打包/发布入口
│   ├── package_delta.py          # 三流增量检测、打包与发布入口
│   └── restore.py                # 在线/离线下载、校验、安全解压与 SQLite 合并
├── systemd/                      # ECS 每周定时增量任务单元
└── tests/                        # 离线回归测试
```

## 2. 还原后的 `data/` 目录

`python scripts/restore.py` 解压输出至 `data/`（已被 `.gitignore` 忽略），并在目标目录写入 `.weimingzi-restore.json` 记录已应用版本：

```text
data/
├── db/
│   ├── asr_pipeline.db           # ASR 状态库（脱敏）
│   ├── biliyt.db                 # 多平台归档库（脱敏，含 FTS5 trigram）
│   ├── polished.db               # 润色精校索引库（脱敏）
│   └── deltas/                   # 增量库（restore.py 自动事务合入主库）
├── transcripts/{bili_23191782,yt_wujixuanshi}/
├── polished/{bili_23191782,yt_wujixuanshi}/
└── archive/{bilibili/bili_23191782,youtube/yt_wujixuanshi}/
```

## 3. SQLite 主库表说明

- **`asr_pipeline.db`**：`media_items`（保留相对路径与元数据，清空本机路径、私服地址与运行字段）。
- **`biliyt.db`**：`profiles`、`profile_snapshots`、`videos`、`dynamics`、`articles`、`comments`、`favorites`、`favorite_items`、`search_fts`（FTS5 `trigram`，检索词需 ≥ 3 字；不导出 `sync_runs`）。
- **`polished.db`**：`polished_documents`（`db_schema_version: 2`，以视频为单位按 `(source_group, video_id)` 唯一标识，多 P 合集在对应 `.md` 内以 `## P01 ...` / `## P02 ...` 分节并记录 `part_count`、标题、相对路径、SHA-256、模型与字数）。

## 4. 发布元数据约定

- **`catalog/releases.json`**：`schema_version: 1`，定义每条流的 `base` 和有序 `deltas`（含 `manifest_sha256`、`base_tag`、`parent_tag`、`sequence`）。
- **`MANIFEST.json`**：新版本为 `schema_version: 2`（`asr`/`archive` 为 `db_schema_version: 1`，`polished` 视频级精简版为 `db_schema_version: 2`），包含分包列表、`SHA-256` 与 `CHANGES.jsonl` 摘要；恢复器同时兼容旧 v1 资产。
- **`CHANGES.jsonl`**：记录每个增量版本新增/更新的实体；评论载体按 `group:comments:carrier_kind:oid` 整组替换（支持空集合清空该载体旧评论），未出现在上游部分快照中的历史实体不会误删。
