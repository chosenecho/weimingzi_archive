# 归档架构

项目用 Python 脚本接收上游成果，以文件和 SQLite 组织数据。归档范围见 [PRD](PRD.md)，操作步骤见[维护手册](MAINTENANCE.md)。

## 数据流

```mermaid
flowchart TD
    subgraph upstream["上游成果"]
        A["biliyt-archiver · 公开资料"]
        B["qwen3-asr-pipeline · 转写与字幕"]
        C["pi-polisher-agent · 润色稿"]
    end
    A --> V["archive-v2 私有库"]
    V --> P2["公开投影与增量"]
    P2 --> R
    B --> S["输入快照与来源复核"]
    C --> S
    S --> E["筛选、脱敏、索引"]
    E --> P["基线或增量打包"]
    P --> V2["校验与发布"]
    V2 --> R["GitHub Releases"]
    R -->|确认上传后更新| I["Git · 目录、索引、清单"]
    I -.->|下次增量| E
    R --> T["公开恢复"]
    T --> L["本地归档"]
```

`archive-v2`、`asr` 和 `polished` 是当前三条独立数据流。标签、索引与恢复状态互不混用。历史 Release、标签、清单和静态目录仍可用于查询与取证，不属于当前运行链。

## 本地布局

| 数据流 | 文件目录 | 主库或目录 | 内容 |
| --- | --- | --- | --- |
| `archive-v2` | `data/archive-v2/` | 内容寻址目录、SQLite 目录和 `search_fts` | 账号资料、视频及分 P、动态、专栏、评论、收藏、封面、配图、字幕和其他独立原件 |
| `asr` | `data/transcripts/<账号>/` | `data/db/asr_pipeline.db` | 原始转写、字幕、逐字时间轴和完成状态 |
| `polished` | `data/polished/<账号>/` | `data/db/polished.db` | 按视频组织的润色稿及分 P 信息 |

`archive-v2` 以内容摘要保存原件，以实体和观察记录关联来源。公开目录由私有目录重新投影，筛选、脱敏和公开版本不反写原件。`asr`、`polished` 以文件摘要核对归档字节，以内容指纹判断是否需要新版本。

## 模块分工

| 环节 | 模块 | 职责 |
| --- | --- | --- |
| 输入与导出 | `source_snapshot.py`、`export_policy.py`、`polished_export.py` | 制作输入快照、复核来源、限定归档主体并脱敏 |
| 索引 | `entity_index.py`、`archive_v2/store.py` | 为 ASR、润色稿或 `archive-v2` 保存实体、文件和版本关系 |
| 基线 | `baseline.py`、`package_asr.py`、`package_polished.py`、`archive_v2/release.py` | 生成可独立恢复的完整版本 |
| 增量 | `package_delta.py`、`polished_delta.py`、`archive_v2/release.py` | 只打包发生变化的实体或公开文件，并校验父版本 |
| 发布 | `release_metadata.py`、`publish_state.py`、`archive_v2/publish.py`、`publish_archive_v2.py` | 生成清单、续传资产、核对远端摘要、更新索引并推送 Git |
| 恢复 | `restore.py`、`restore_archive_v2.py`、`archive_v2/release.py` | 校验资产、下载续传、恢复基线和按顺序应用增量 |

`archive_common.py` 提供 ASR、polished 共用操作和静态历史索引读取。`entity_index.py` 保存公开实体指纹；`archive_v2` 保存原件、内容提取和观察，不依赖旧 `biliyt.db` 或旧评论数组结构。

## 发布与恢复

- **Git** 保存公开目录、统计、实体指纹、发布索引和 `manifests/<tag>/` 清单。`catalog/releases.json` 管理 ASR、polished，并保留旧 `archive` 的静态历史行。`catalog/archive-v2-releases.json` 管理 `archive-v2`。
- **GitHub Releases** 保存数据包、清单和校验文件。ASR、polished 继续使用 v1/v2 清单；`archive-v2` 使用独立的 `ARCHIVE-V2-RELEASE.json`。
- **本地维护状态** 包括输入快照、暂存包和发布恢复记录。全部远端资产确认后才提交并推送 Git 元数据。

ASR、polished 从各自基线开始，按发布索引中的父版本和序号应用增量。运行入口只接受这两条流；旧 `archive` 标签会作为不支持的模块在写入前拒绝。

`archive-v2` 将原件保存为 `objects/<摘要前两位>/<SHA-256>`，同一路径的新内容形成版本。交付、文件归属、内容提取、评论观察和历史数据库事实分表保存，检索索引可由原件与观察重建。未登记对象先用 `audit-objects` 报告，再用 `quarantine-objects` 隔离，不能静默删除。

`archive-v2` 公开快照删除私有到公开的哈希映射和旧发布状态。大文件按字节区段记录，分部以 450 MiB 原始数据为目标，恢复时拼回整文件并核对摘要，单个资产不得超过 2 GiB。`applied_releases` 记录已恢复的基线、父版本、序号和清单摘要，重复应用不增加内容。

## 自动增量发布

`scripts/publish_archive_v2.py run` 接收当前上游目标目录，把完整目录按内容摘要写入私有库。相同目录再次运行复用固定投递键，不新增交付。公开工作库只投影发生变化的公开文件，`public-delta` 生成下一条增量并取得连续序号。

动态和专栏目录下的 `comments.json` 按评论包提取，`comments.md` 用于阅读。评论比较按文件版本、载体和评论标识排序，保留所有业务字段，忽略各库自行分配的行号。

生产任务还从上游 SQLite 只读导出 B 站主页统计，经独立交付进入同一私有库。公开端用 `profile/history/observations.json` 恢复按采集时间标识的 `profile_snapshot` 记录，字段见[维护手册](MAINTENANCE.md)。

发布顺序固定为核对本地清单、续传 GitHub 草稿、核对每个远端资产摘要、发布 Release、写入清单和索引，最后提交并推送 `main`。`work-root/pending.json` 固定未完成批次的标签、父版本、序号和包目录；失败重试只补缺少步骤。

`scripts/restore_archive_v2.py` 读取新索引，下载并校验基线和后续增量，恢复到 `data/archive-v2/`。更换基线时使用新的空目录，不沿用旧库、旧链增量或恢复状态。

## 测试矩阵

| 范围 | 必测内容 |
| --- | --- |
| 输入与导出 | 来源变化检测、主体白名单、私有路径与凭据清除 |
| ASR、polished | 基线、增量、索引重建、共享文件清理、幂等重放 |
| `archive-v2` | 原件不变、独立文件、部分评论观察、公开投影、内容寻址与隔离 |
| 发布 | 清单与摘要核验、草稿续传、中断恢复、远端确认后再更新 Git |
| 恢复 | 全新目录、父版本约束、损坏资产拒绝、重复应用不增加内容 |
| 历史边界 | 历史资产仅供查询，当前索引只列出同一基线及其增量，禁止跨链合并 |

自动化测试离线运行。真实资料验证只写隔离目录；发布验证必须使用专门授权，并与离线测试分开报告。

### 采集契约与检索

检索索引可以从 `records`、`comments` 和 `legacy_observations` 重新生成。全量重建和单条更新都只在检索标题与正文中移除嵌入的 NUL 字符，避免不同 SQLite 版本在空字符处产生不同的分词结果。原始对象、提取正文、评论载体标识与历史字段保持不变。索引行号仅供库内关联，重建后可能变化。

`meta.search_version` 记录本地检索规则版本（当前为 1）。旧库恢复、重复应用同一基线或增量、首次入库时，在写锁下执行一次升级。重建在同一事务内替换 FTS5 表、重建 `search_keys`、运行 FTS5 `integrity-check` 并写入版本，失败回滚。新基线在计算摘要前验证分发副本。恢复已发布基线先按清单验证原始字节，再升级隔离目录中的数据库。发布链、原资产摘要与归档格式版本不变。

`archive_v2/audit.py` 只读检查对象、数据库关联、检索文档和实际查询。迁移对照按平台、目标、相对路径、摘要和大小核验文件。记录还比较类型与逐条标识，只有已改用路径键的字幕按来源文件版本匹配。评论按来源文件、载体、回复标识及内容核验。`archive_v2/audit_catalog.py` 负责发布链、跨流覆盖和可选的 GitHub 摘要检查。旧库与旧清单只作为对照输入。

采集文件遵循 [biliyt-archiver ec8eb00 数据契约](https://github.com/chosenecho/biliyt-archiver/blob/ec8eb0046f9ba138046d5ab3aa2aa03d276a3e8d/DATA_CONTRACT.md)。这是 v0.2.2 之后的主分支提交，报告中用 `v0.2.2+ec8eb00` 标识。上游 SQLite 升到 3，archive 分发格式仍为 2。私有库保留接收范围内的文件字节和未知字段。公开库单独脱敏。播放列表、候选媒体格式和字幕列表不代表文件已下载。音视频与运行状态不进入发布包。

`archive_v2/contract.py` 固定契约文档的版本、提交和换行归一化后的 SHA-256。日、周巡检分别检查采集机工作树的文档、上游 main 的文档和公私库的 `meta.contract_sha256`。任何一项缺失、无法读取或不一致都会报错。文档检查无法发现上游未写入契约的行为变化，跨仓样本测试和历史数据核验仍须执行。

旧库首次恢复、写入或显式升级时，在写锁和同一事务内核对待处理对象摘要、重算受影响的派生记录、核对历史评论、重建 FTS5 并写入契约标记。原始对象、投递链与历史数据库观察不参与重写。未知契约标记阻止升级。查询和巡检不触发写入。归档格式仍为 2。

`ArchiveStore.video_metadata(video_id)` 按完整作品或分 P ID 选择最新视频记录，核对对象摘要后解析本库的 JSON。跨目标重名时用 `platform`、`target_id` 限定。章节标题只追加到视频的检索正文，原始简介和结构化记录不变。增量写入和重建共用同一规则。FTS5 使用 trigram，一两个字的纯文字或数字查询改用视频检索正文的字面匹配。

- `extract.py` 先识别任意媒体前缀下的 `*.info.json`。视频保留完整分 P ID，评论区优先使用 aid，再从 bvid、id 或 display_id 的完整 BV 号换算。SRT/VTT 保留纯数字台词，过滤时间码、提示标识和 VTT 控制块。
- `attachments.py` 按完整相对路径区分字幕格式、弹幕和图片。元数据晚到时补关联。动态及专栏配图只关联条目 images 目录下非空的 JPG、JPEG、PNG、WebP、GIF 和 AVIF 文件。
- `content.py` 按目标、路径与投递顺序关联专栏。Markdown 有正文时优先，并在 payload 保留 `json_body`、`json_body_source` 与 Markdown 摘要。仅交付 Markdown 时可更新现有专栏，不创建新专栏。缺少有效 Markdown 时依次尝试 opus_detail、view.opus、html_text、view.content 和 meta.summary。只有摘要时可检索摘要，正文留空。
- `details.py` 保存主页、合集、收藏夹和成员。只有一个有效的 season_id 或 series_id 才能确定类型。双有或双缺时按来源文件版本和位置保留原对象。相同的主页与旁置合集数组仅生成一套条目。
- `comments` 逐次保留观察，`comment_flags` 保存各次置顶及 UP 主参与标记。`current_comment_flags` 按平台、目标、rtype、oid 和 rpid 合并共享评论区。已有载体优先，再比较抓取时间，同一时刻优先视频或专栏。历史标记取并集，未覆盖的旧回复继续保留。展示键仍含代表载体。评论正文保持原消息，检索另纳入图片标记、链接标题、表情、提及和代表载体标题。独立评论包、播放列表和分 P 都能提供上下文。
- 专栏只在派生文本中补入旧 Markdown 漏掉的 Opus 标题、列表和扩展节点。无法渲染的段落可由 HTML 补足，候选来源包含 `opus_detail.h5_content`。动态解析直播推荐、直播、音乐和附加视频卡片。失效的转发保留转发标记，不把 0 当作原动态标识。
- `profile_samples` 按目标和快照 ID 保存历史主页统计，普通主页按时间和四项统计识别。当前主页优先，缺失时使用最近的有效历史快照。`profile/history/observations.json` 的时间序列和旧数据库观察继续独立保留。
- `.biliyt/manifests/` 内的历史 JSON 仅作为私有原件保留，不提取业务记录或恢复进度。公开投影策略 3 移除视频位置、可选个人资料和关系字段。YouTube 格式布局及字幕请求选项留在元数据中。同步报告和状态数据库仍在上游管理。
