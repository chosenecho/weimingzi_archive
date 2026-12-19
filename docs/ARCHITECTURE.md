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
