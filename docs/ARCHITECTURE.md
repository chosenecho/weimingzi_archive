# 归档架构

项目使用 Python 脚本批量读取上游成果，以文件和 SQLite 组织数据。归档范围见 [PRD](PRD.md)，操作步骤见[维护手册](MAINTENANCE.md)。

## 数据流

```mermaid
flowchart TD
    subgraph upstream["上游成果"]
        A["biliyt-archiver · 公开资料"]
        B["qwen3-asr-pipeline · 转写与字幕"]
        C["pi-polisher-agent · 润色稿"]
    end
    subgraph repo["weimingzi_archive"]
        S["输入快照与来源复核"] --> E["筛选、脱敏、整理"]
        E --> F["建立实体索引"]
        F --> G["基线打包"]
        F --> D["与已发布指纹比较"] --> H["增量打包"]
        G --> P["校验与发布"]
        H --> P
    end
    A --> S
    B --> S
    C --> S
    P --> R["GitHub Releases · 归档资产"]
    R -->|确认上传后更新| I["Git · 目录、索引、清单"]
    I -.->|下次增量| D
    I --> T["restore.py · 校验与合并"]
    R --> T
    T --> L["本地归档"]
```

## 归档流与本地布局

三条流独立发布，按平台、视频及分 P 标识关联。默认恢复到 `data/`，主库位于 `db/`。

基线和增量共用已完成成果的文件检查。内容指纹决定是否生成增量，文件摘要校验实际归档字节。互动统计随资料首次收录或实质修订保存，单独变化不触发增量。目录、数据库和全文索引随资料同步更新。实施与验证记录见[开发方案](MAINTENANCE.md#归档一致性开发方案)。

| 归档流 | 文件目录 | 主库及主要内容 |
| --- | --- | --- |
| `archive` | `archive/<平台>/<账号>/` | `biliyt.db` 保存账号、视频、动态、专栏、评论、收藏及全文索引 `search_fts` |
| `asr` | `transcripts/<账号>/` | `asr_pipeline.db` 的 `media_items` 关联转写、字幕和时间轴 |
| `polished` | `polished/<账号>/` | `polished.db` 的 `polished_documents` 按 `(source_group, video_id)` 唯一标识视频，多 P 在同一 Markdown 内分节 |

## 模块分工

| 环节 | `scripts/` 下的模块 | 职责 |
| --- | --- | --- |
| 输入与导出 | `source_snapshot.py`、`export_policy.py`、`polished_export.py` | 备份数据库、复核源文件、筛选归档主体并脱敏。各上游之间没有统一事务 |
| 数据与索引 | `archive_schema.py`、`entity_index.py` | 定义表结构和关联，以标识区分实体，以指纹识别修订 |
| 基线 | `baseline.py`、`package_archive.py`、`package_asr.py`、`package_polished.py` | 打包指定范围的完整数据，建立初始索引 |
| 增量 | `package_delta.py`、`polished_delta.py` | 对照 `catalog/items_*.jsonl` 提取变更，打包并离线验证 |
| 发布 | `release_metadata.py`、`publish_state.py` | 生成清单、核对远端资产、记录发布进度并更新 Git |
| 恢复 | `restore.py` | 解析依赖、下载校验、安全解压、合并数据库和关联文件 |

`archive_common.py` 提供文件操作、分包、摘要和清单校验等共享能力。

## 发布与恢复

- **Git** 保存 `catalog/*.csv` 目录、`stats.json` 统计、实体指纹、`catalog/releases.json` 发布索引及 `manifests/<tag>/` 清单文件。
- **GitHub Releases** 保存数据包和校验文件。新发布使用 v2 清单，附 `CHANGES.jsonl`。恢复器兼容历史 v1 清单。含账号、收藏或明确移除事件的 Archive 增量使用数据库版本 3，旧版恢复器会拒绝读取，须先更新脚本。
- **本地维护状态** 包括输入快照、暂存包、缓存和发布恢复记录。正式发布先核对本批全部 Release，再提交并推送 Git 元数据。中断后凭记录复核远端进度。

每条流从基线开始，按发布索引中的基线、父版本和序号依次应用增量。索引固定清单 SHA-256，清单列出分包及摘要。历史补录按发布顺序合并。

部分上游快照缺少某条记录时，保留已有实体。评论按所属视频、动态或专栏整组替换，明确的空集合可清空该组。合并后只清理已被替换且不再被引用的文件。

目标目录的 `.weimingzi-restore.json` 记录已应用版本、清单摘要、恢复范围和文件。后续增量须满足父版本的范围约束。同一范围和版本下，增量合并结果应与完整归档逻辑一致。


### 历史归档对比

`package_delta.py --published-cache` 通过 `published.py` 在临时目录恢复已发布数据库，`semantic.py` 比对作品正文和附件，`incremental.py` 将已发布评论与本次采集按载体和评论 ID 合并。对比只决定哪些实体需要发布，文件脱敏独立执行。历史数据库和采集目录均只读，恢复端沿用原有增量格式。

## Archive 格式 2

`scripts/archive_v2/` 是正式的 `archive` 存储和发布链。`asr`、`polished` 继续使用各自的发布链；旧 `archive` Release、标签和备份只保留查询，不参与日常运行。

内部目录由 SQLite 目录和 `objects/<摘要前两位>/<SHA-256>` 原件组成。原件按字节保存，同一路径的新内容形成版本。交付、文件归属、内容提取、评论观察和历史数据库事实分表保存，检索索引可由原件和观察重建。目录打开时只检查结构，写入通过临时文件、摘要核对和进程锁提交。未被目录登记的对象经 `audit-objects` 报告，再用 `quarantine-objects` 隔离，不能静默删除。

公开目录从确定的内部目录重新投影。筛选、脱敏、公开版本和检索只写入公开目录，不回写内部原件。公开快照删除私有到公开的哈希映射和旧发布状态。发布清单使用 `ARCHIVE-V2-RELEASE.json` 和独立校验表，标签为 `archive-v2-base-*` 或 `archive-v2-delta-*`。基线包含完整快照，增量只包含公开字节发生变化的文件。单个大文件在清单中按字节区段记录，分部按 450 MiB 原始数据目标打包，恢复时先拼回整文件再核对全文件摘要。单个资产不得超过 2 GiB。

`applied_releases` 记录已恢复的基线、父版本、序号和清单摘要。增量只在父版本已存在且序号连续时写入，固定投递标识使中断重试和重复应用不增加内容。新恢复入口遇到旧 `archive` 清单会在写入前停止，不调用旧读取器、评论数组合并或整组替换代码。具体命令见[维护手册](MAINTENANCE.md#6-archive-格式-2-迁移与发布)，完整迁移步骤见[迁移方案](ARCHIVE_MIGRATION.md)和[开发计划](ARCHIVE_MIGRATION_PLAN.md)。

## 自动增量发布

`scripts/publish_archive_v2.py run` 接收当前上游目标目录，把完整目录按内容摘要写入私有库。相同目录再次运行复用固定投递键，不新增交付。公开工作库只投影发生变化的公开文件，`public-delta` 在副本中生成下一条增量并取得新的连续序号。

发布顺序固定为：核对本地清单和校验表，创建或续传 GitHub Release 草稿，逐个核对远端资产摘要，发布 Release，再把清单副本和记录写入 `manifests/<tag>/` 与 `catalog/archive-v2-releases.json`，最后提交并推送 `main`。`work-root/pending.json` 固定尚未完成批次的标签、父版本、序号和包目录；失败重试只补缺少步骤。Git 元数据在 Release 全部确认后才推送。

`scripts/restore_archive_v2.py` 是普通归档下载入口。它读取发布索引，下载并校验新基线和后续增量，调用新恢复器得到 `data/archive-v2/`。普通入口和自动发布器都不读取旧 `archive` 清单。
