# 目录与数据结构

## 1. Git 仓库目录

主分支只提交轻量文本索引、哈希账本、脚本和文档：

```text
weimingzi_archive/
├── README.md                     # 入口说明与快速还原
├── AGENTS.md                     # AI Agent 协作约定
├── CONTENT-RIGHTS.md             # 权利归属与争议处理
├── LICENSE                       # 代码与文档 MIT 许可
├── catalog/                      # 在线可检索目录（UTF-8 CSV + stats.json）
│   ├── stats.json                 # 统计唯一事实源
│   ├── releases.json              # 已发布恢复链与 manifest SHA-256
│   ├── items_asr.jsonl            # ASR 已发布实体摘要
│   ├── items_archive.jsonl        # 归档实体与评论载体摘要
│   ├── items_polished.jsonl       # 润色精校已发布实体摘要
│   ├── asr_bili_23191782.csv
│   ├── asr_yt_wujixuanshi.csv
│   ├── polished_bili_23191782.csv
│   ├── polished_yt_wujixuanshi.csv
│   ├── videos_bili_23191782.csv
│   ├── videos_yt_wujixuanshi.csv
│   ├── dynamics_bili_23191782.csv
│   └── articles_bili_23191782.csv
├── manifests/                    # 各快照版本的 MANIFEST.json 与 SHA256SUMS.txt
│   ├── asr-base-YYYY.MM.DD-YYYY.MM.DD/
│   ├── asr-delta-YYYY.MM.DD-YYYY.MM.DD/
│   ├── archive-base-YYYY.MM.DD-YYYY.MM.DD/
│   ├── archive-delta-YYYY.MM.DD-YYYY.MM.DD/
│   ├── polished-base-YYYY.MM.DD-YYYY.MM.DD/
│   └── polished-delta-YYYY.MM.DD-YYYY.MM.DD/
├── docs/
│   ├── LAYOUT.md                 # 本文件
│   └── MAINTENANCE.md            # 发版与验收流程
├── scripts/
│   ├── package_asr.py            # ASR 流打包与发布
│   ├── package_archive.py        # 多平台归档流打包与发布
│   ├── package_polished.py       # 润色精校流打包与发布
│   ├── package_delta.py          # 指纹变化检测、增量打包与迁移
│   ├── archive_common.py         # manifest、发布链、哈希与原子写入
│   ├── publish_state.py          # 发布事务与远端对账
│   ├── export_policy.py          # 导出白名单、脱敏与输出检查
│   ├── export_constants.py       # 不依赖流程代码的导出规则常量
│   ├── entity_index.py           # 内容规范化、实体摘要与已发布索引
│   ├── release_metadata.py       # 目录、统计、README 与基线发布上下文
│   ├── source_snapshot.py        # 固定输入与前后观测复核
│   └── restore.py                # 下载、校验、依赖检查与事务合并
└── tests/                        # unittest 临时数据库与故障注入
```

## 2. 还原后的 `data/` 目录

运行 `python scripts/restore.py` 后，资产解压至仓库根目录下的 `data/`（已被 `.gitignore` 忽略）：

```text
data/
├── db/
│   ├── asr_pipeline.db           # ASR 状态库（相对路径，已脱敏）
│   ├── biliyt.db                 # 多平台合并库（相对路径，已脱敏，含 FTS5）
│   ├── polished.db               # 润色精校轻量索引库（相对路径，已脱敏）
│   └── deltas/                   # 时间段增量库（restore.py 自动合入上述基线库）
├── transcripts/                  # 来自 asr-base-* 与 asr-delta-*
│   ├── bili_23191782/            # *.txt / *.srt / *.json（词级时间戳）
│   └── yt_wujixuanshi/           # *.txt / *.srt
├── polished/                     # 来自 polished-base-* 与 polished-delta-*
│   ├── bili_23191782/            # *.md（文件头含 `# 标题`，与 transcripts 同名一一对应）
│   └── yt_wujixuanshi/           # *.md（文件头含 `# 标题`，与 transcripts 同名一一对应）
└── archive/                      # 来自 archive-base-* 与 archive-delta-*
    ├── bilibili/bili_23191782/   # profile、dynamics/、articles/、videos/、comments/、images/
    └── youtube/yt_wujixuanshi/   # videos/（.info.json、平台 .srt、封面）
```

## 3. 版本标签与分包约定

- **统一版本标签与标题规范**（同区间修订追加 `-r2`）：
  - **Tag**：`<stream>-<base|delta>-YYYY.MM.DD-YYYY.MM.DD`
    - 全量基线：`asr-base-YYYY.MM.DD-YYYY.MM.DD`、`archive-base-YYYY.MM.DD-YYYY.MM.DD`、`polished-base-YYYY.MM.DD-YYYY.MM.DD`
    - 时间段增量：`asr-delta-YYYY.MM.DD-YYYY.MM.DD`、`archive-delta-YYYY.MM.DD-YYYY.MM.DD`、`polished-delta-YYYY.MM.DD-YYYY.MM.DD`（打包本次新增或更新的实体及 `data/db/deltas/*.db`，按发布链由 `restore.py` 自动合并；标签日期不决定应用顺序）
  - **Title**：`[ASR · 全量|增量] YYYY-MM-DD ~ YYYY-MM-DD`、`[归档 · 全量|增量] YYYY-MM-DD ~ YYYY-MM-DD`、`[润色 · 全量|增量] YYYY-MM-DD ~ YYYY-MM-DD`
- **归档格式**：UTF-8 PAX `.tar.gz`，大体积分组按原始体积 ≤ 450 MB 拆分为 `-partXX.tar.gz`，单包严格低于 GitHub Releases 2 GiB 限制，随附 `MANIFEST.json` 与 `SHA256SUMS.txt`。
- **分包前缀**：
  - `asr-<group>-text.tar.gz`（`light`）、`asr-<group>-json-partXX.tar.gz`（`full`）、`asr-pipeline-db.tar.gz`（`light` / `sqlite-db`）
  - `polished-<group>-md.tar.gz`（`light` / `markdown`）、`polished-meta-db.tar.gz`（`light` / `sqlite-db`）
  - `archive-<group>-md.tar.gz`（`light`）、`archive-biliyt-db.tar.gz`（`light` / `sqlite-db`）、`archive-<group>-images[-partXX].tar.gz`（`images`）、`archive-<group>-{meta-json,platform-srt,comments-json-partXX,raw}.tar.gz`（`raw`）
- **排除项**：`.mp4`/`.mkv`/`.m4a` 等音视频文件、中间缓存、`sync_runs` 本地运行日志、Cookies/配置文件及任何非白名单创作者数据。

## 4. 数据库核心表

### `data/db/biliyt.db`

| 表名 | 说明 |
| --- | --- |
| `profiles` / `profile_snapshots` | UP 主资料与粉丝/播放快照（仅白名单 `target_id`） |
| `videos` | B 站与 YouTube 视频元数据（合并自历史下载目录与归档库） |
| `dynamics` / `articles` | B 站动态与专栏正文、统计与本地相对路径 |
| `comments` | 视频、动态、专栏精选评论（含 `is_pinned`、`is_up_comment`） |
| `search_fts` | FTS5 虚拟表（`tokenize = 'trigram'`，检索词需 ≥ 3 字），索引视频、动态、专栏与评论 |
| `sync_runs` | 已清空（不导出本机运行记录） |

### `data/db/asr_pipeline.db`

| 表名 | 说明 |
| --- | --- |
| `media_items` | 转录任务记录，含平台分组、视频 ID、时长、状态与归一化后的输出相对路径 |
| `pipeline_runs` | 兼容表结构，新导出不复制上游运行记录 |

逻辑 schema v1 的 `media_items` 显式保留现存已发布基线的 33 列形状，供旧基线合并新增量。私服地址、音频本机路径、任务标识与运行诊断清空；未知上游列不复制。任务时间、重试次数、进度及本机文件时间等运行字段不参与内容指纹。

### `data/db/polished.db`

| 表名 | 说明 |
| --- | --- |
| `polished_documents` | 润色精校文档索引表，以 `(source_group, video_id)` 唯一标识，记录标题、日期、原 ASR 路径、成稿 `.md` 相对路径与 SHA-256、润色状态、模型标识、字数及审校/修订计数（不导出本机路径、运行日志或中间轮次草稿） |

## 5. 发布控制元数据

`catalog/releases.json` 的 `schema_version` 为 1。每条流包含一个 `base` 和按应用顺序排列的 `deltas`。每条记录有 `tag`、`manifest_sha256`；增量还含 `base_tag`、`parent_tag`、连续递增的 `sequence`。新基线替换该流的当前恢复链；旧资产仍可显式按标签获取。

新基线的固定统计保存在 `catalog/baselines/<tag>.json`，与发布元数据同事务推进。README 基线摘要只使用对应 manifest 与该快照；当前累计统计仍保存在 `catalog/stats.json`。

新 manifest 为 `schema_version: 2`，数据库结构另用 `db_schema_version: 1`。增量声明 `base_tag`、`parent_tag`、`sequence`；`changes` 声明 `CHANGES.jsonl` 的名称和 SHA-256；`source_snapshot` 保存规则版本、输入摘要与一致性保证类型。现有资产字段保留，旧 v1 manifest 继续读取。

每个新 Release 的 `CHANGES.jsonl` 是控制文件，不受 preset 过滤，纳入 `SHA256SUMS.txt`。每行保存实体键、内容摘要、文件路径及摘要、变化类型和发布标签；评论以 `group:comments:carrier_kind:oid` 为实体键。评论载体按整组替换，空集合也可表达删除该组旧评论；其他上游暂时缺失的实体不自动删除。

三条流的 `items_*.jsonl` 首行 `_meta` 声明格式和 `initialized`。后续行按 `entity_key` 排序，包含 `fingerprint_version`、`content_sha256`、`files`、`file_sizes`、`last_release_tag` 及统计字段。未初始化状态必须先从完整已发布恢复结果迁移，或显式选择完整重发，见 [维护流程](MAINTENANCE.md)。

## 6. 本地暂存与恢复状态

以下内容不提交 Git：

- `.state/publication.lock`：三条发布入口共用的进程锁，进程退出后由操作系统释放。
- `.state/publish/<id>.json`：父提交、资产摘要、阶段与发布提交。
- `.state/publish/<id>/metadata/`：待发布目录；写入正式目录前先在此准备。
- `release_dist/.staging/<run-id>/<tag>/`：每任务独立的打包目录；`inputs/` 是冻结的数据库与文件，`metadata/` 是可审阅目录副本。打包期间持目录 OS 锁，`.package-owner.json` 记录归属，journal 固定该目录；已有产物不删除重建。只有归属匹配的默认任务目录可在完成后自动清理。
- `<dest>/.weimingzi-restore.json`：本地 schema v2，记录已应用版本、实际范围、资产分类及成员路径和进行中的操作；与公开 manifest、数据库版本独立。文件丢失后不能仅凭数据库存在就认定依赖已完成。旧 v1 先备份为 `.weimingzi-restore.json.v1.bak`；仅有扁平路径而缺少缓存成员证据的旧记录标为 `legacy-unverified`，需从基线重放重建。
- `<dest>/.weimingzi-restore.lock`：目标目录的操作系统进程锁。单次恢复和在线多版本恢复均持锁，`--list` 不加锁；进程退出自动释放，锁文件保留。跨目标目录并发时使用独立下载缓存。

恢复先检查匹配范围的完整祖先链及普通文件存在性，再解压到临时目录，检查模块、分组和数据库路径归属；选择数据库的增量（包括空增量）还要检查对应主库存在、未链接且结构有效，再应用文件与数据库。普通文件检查不比较旧祖先正文哈希，允许后继覆盖同路径。缺失文件时不登记本版完成。恢复日志在内容写入前失效本版及后继，成功后只记录本次范围；基线覆盖会失效同流全部旧声明，避免异基线混链。其他流保留。中断只能重放相同版本与范围。数据库合并出错会回滚。文件写入与数据库事务之间没有共同原子提交，日志承担重放协调。

恢复函数返回 `RestoreResult`，以 `applied`、`saved_only`、`no_match`、`listed` 区分应用、仅保存离线增量、无匹配资产与预览。只有满足依赖且应用成功的范围写入完成记录。
