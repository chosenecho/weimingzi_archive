# 发版与维护流程

归档流、模块分工和测试范围见[归档架构](ARCHITECTURE.md)。运行环境为 Python 3.10+ 标准库，发布 GitHub Release 还需要已登录的 `gh` CLI 和仓库写权限。归档主体只允许 `bili_23191782`、`yt_wujixuanshi`。

## 1. 上游目录

- **ASR**：`qwen3-asr-pipeline`，本地默认 `C:\WorkSpace\asr`，ECS 默认 `/opt/qwen3-asr-pipeline`。输入为 `data/pipeline.db` 和 `data/transcripts/`。
- **公开资料**：`biliyt-archiver`，本地默认 `C:\WorkSpace\bli-youtube` 和 `D:\bili_yt_dl`，ECS 默认 `/opt/biliyt`。当前由 `archive-v2` 接收稳定目录。
- **润色**：`pi-polisher-agent`，本地默认 `C:\WorkSpace\project\pi-polisher-agent`。输入为 `.data/state.db` 和 `output/<账号>/*.md`。

快照会复核文件集合、原始内容和 SQLite 版本。遇到 `File changed`、`file set changed` 或 `Database changed` 时，等待上游稳定后使用新的空输出目录重跑。不同来源之间没有统一事务。

## 2. 初始化 ASR、polished 指纹

仅首次初始化或重建索引时执行。先把当前公开链完整恢复到隔离目录，再生成 `catalog/items_*.jsonl`：

```bash
python scripts/restore.py --modules polished asr --preset full --dest ./_published_baseline
python scripts/package_delta.py --modules polished asr --bootstrap-from ./_published_baseline
```

重建时保留与还原版本对应的 `catalog/releases.json` 和 `manifests/`。脚本先校验每条基线和增量，再读取实体指纹。数据库或原文件被修改、版本不连续或还原范围不足时停止，不改写索引。确需把当前上游全量作为增量重新发布时，才显式使用 `--allow-uninitialized-index`。

历史 `archive` 行只用于下游读取旧目录与版本事实，不参与指纹初始化、增量检测或恢复。

## 3. ASR、polished 基线和发布

输出目录必须是新的空目录。暂存区带有 `.weimingzi-stage`，程序会记录目录身份和内容摘要；发布完成后只清理摘要匹配的目录。旧包或已被改动的目录会保留，不能自动删除。

```bash
# 本地打包并生成待发布元数据
python scripts/package_asr.py package --tag auto --update-repo-metadata
python scripts/package_polished.py package --tag auto --update-repo-metadata

# 核对 metadata、清单和资产后再发布
python scripts/package_asr.py publish --tag <tag> --skip-package --clean
python scripts/package_polished.py publish --tag <tag> --skip-package --clean
```

发布器先核对本地清单、校验表和暂存摘要，再续传 GitHub Release。每个资产上传后都核对远端摘要；全部 Release 确认成功后才更新目录、提交并推送 `main`。中断时保留原包、恢复记录和标签，用相同命令重试。不要改写已上传包的摘要求避开发布失败。

## 4. ASR、polished 增量

```bash
# 只检测
python scripts/package_delta.py --modules all --dry-run

# 本地打包并执行离线恢复验证
python scripts/package_delta.py --modules asr polished

# 检测、打包、验证、发布 Release 并推送 main
python scripts/package_delta.py --modules asr polished --publish
```

`--parallel` 只并行处理 ASR、polished。两条流都在隔离快照中检测；完成来源复核后才打包，并用独立临时目录执行离线恢复验证。任一流失败时本批不发布。该模式不提供跨上游的原子快照。

增量只写入完整发布后的元数据。`manifest`、`CHANGES.jsonl`、校验表和 Release 资产必须保持生成时的原始字节，不能依赖 Git 改变换行。发布中断后复用已有草稿、原标签和暂存包；若远端摘要冲突或 Git 状态改变，保留现场并核对，禁止强推或另造标签覆盖。

## 5. 恢复规则

`restore.py` 只接受 `asr`、`polished`。旧 `archive` 标签会在写入前作为不支持的模块被拒绝。

每条流从自己的基线开始，按索引中的父版本、序号和范围应用增量。已在目录中记录了后继版本时，不能单独重放旧增量。切换范围时从基线在新目录重建，避免覆盖其他账号或其他已恢复流。

恢复前核对祖先文件和来源组。只恢复数据库时，不要求此前解包的文本文件存在；完整恢复则检查已记录路径仍是独立普通文件。增量只清理已确认属于当前流、已被替换且不再引用的文件，修改过或归属不明的文件保留。

同一目标目录一次只允许一个写入进程，通过 `.weimingzi-restore.lock` 互斥。下载中断会复用 `.part`。服务器返回错误范围或摘要不符时停止，不能通过删除状态或写入空文件绕过检查。

## 6. archive-v2

`archive-v2` 使用独立的私有目录、公开目录、发布索引和恢复入口。当前发布索引只列出一个基线及其后续增量。旧链 Release、标签、清单和备份仅供历史查询。

### 目录操作

```powershell
python scripts/archive_v2.py init <私有目录>
python scripts/archive_v2.py ingest <私有目录> --source <稳定目录> --platform <平台> --target <目标> --delivery-key <固定标识> --sequence <序号> --observed-at <带时区时间>
python scripts/archive_v2.py verify <私有目录>
python scripts/archive_v2.py stats <私有目录>
python scripts/archive_v2.py metadata <目录> <作品ID> --platform bilibili --target bili_23191782
python scripts/archive_v2.py reindex-videos <本地副本目录>

# 未登记对象先报告，再隔离
python scripts/archive_v2.py audit-objects <私有目录>
python scripts/archive_v2.py quarantine-objects <私有目录> <隔离目录> --report <报告文件>

# 从私有目录生成独立公开目录
python scripts/archive_v2.py public <私有目录> <公开目录> --observed-at <带时区时间>
python scripts/archive_v2.py scan-public <公开目录>
```

原始文件按字节保存，同一路径的新内容形成版本。相同投递标识携带不同内容时停止；未登记对象不能静默删除。公开投影不回写私有原件，也不包含私有到公开的哈希映射。

### 基线与增量

```powershell
python scripts/archive_v2.py pack-base <公开目录> <基线发布目录> --kind public --tag archive-v2-base-<起>-<止> --created-at <带时区时间>
python scripts/archive_v2.py record-base <公开目录> <基线发布目录>

python scripts/archive_v2.py public-delta <私有目录> <公开目录> <增量发布目录> --tag archive-v2-delta-<起>-<止> --base <基线标签> --parent <父标签> --sequence <序号> --created-at <带时区时间>
```

基线必须可由新恢复器单独恢复。增量只在父版本存在且序号连续时应用。没有公开字节变化时不生成包。大文件按偏移分包，恢复后核对整文件摘要；单个发布资产不得超过 2 GiB。

### 自动增量

生产任务在同一把发布锁内先运行 ASR，再运行 `archive-v2`：

```bash
python scripts/publish_archive_v2.py run \
  --private-store /var/lib/weimingzi/archive-v2/private \
  --public-store /var/lib/weimingzi/archive-v2/public \
  --work-root /var/lib/weimingzi/archive-v2/work \
  --repo-root /opt/weimingzi_archive \
  --repo chosenecho/weimingzi_archive \
  --profile-db /opt/biliyt/state/biliyt.db \
  --source bilibili:bili_23191782:/opt/biliyt/downloads/bilibili/bili_23191782 \
  --publish
```

同一批文件再次运行不会生成第二条增量。批次开始前写入 `work-root/pending.json`；上传、远端校验或 Git 推送中断后，用相同命令重试，保留原标签、父版本、序号和包目录。只有远端资产全部核验成功，才更新 `manifests/<tag>/`、`catalog/archive-v2-releases.json` 并推送 `main`。

`--profile-db` 只读上游 B 站主页统计表。归档内的 `profile/history/observations.json` 保存按采集时间排序的数组，每项只有 `target_id`、`fetched_at`、`follower`、`following`、`archive_views`、`likes`。同一时间的相同观察只入库一次。目录内原有的主页文件保持原样。

ECS 从 `scripts/ops/` 安装 `vmz_publish.py` 和 `vmz_audit.py` 到 `/opt/vmz-ops/`，服务定义见 `systemd/weimingzi-publish.service`。保留刷新采集的 `weekly-refresh.conf`。部署后用 `systemctl show weimingzi-publish.service -p ExecStart -p ExecStartPre` 核对实际命令，避免旧的覆盖配置替换新参数。

- ASR 先跑 `python3 /opt/vmz-ops/vmz_publish.py --test`，再用 `--dry-run` 核对当前数据。
- 日巡检检查最新发布、私有和公开映射、采集及线上覆盖。周巡检还核对全部清单与两库对象。执行 `systemctl start vmz-audit-daily.service` 和 `systemctl start vmz-audit-weekly.service` 后，检查 `/opt/vmz-ops/latest.json` 和 `weekly.json` 的时间、版本、错误和待处理项。新增采集允许等待下次发布。
- `dynamic.published_in_window` 统计在线列表中发布时间不早于 `window_start` 的去重动态数。窗口从上一版创建前一小时开始。历史动态更新仍检查文件和发布摘要，不根据近期列表判断是否下架。

### 公开恢复

首次恢复或更换基线时使用空目录。默认目录 `data/archive-v2/` 已有旧库时，保留原目录，使用 `--dest` 指定新目录。只在同一条链内复用目标目录重试或追加增量。

```bash
python scripts/restore_archive_v2.py --list
python scripts/restore_archive_v2.py --dest ./data/current-archive
# 按需选择当前索引中的版本，单独恢复到另一个空目录
python scripts/restore_archive_v2.py --tag <当前链标签> --dest ./data/selected-archive
```

下载器按索引导入基线并顺序应用增量。缓存包在恢复前重新核对清单和文件摘要。`--release-dir` 可只使用本地同链发布目录。目标目录中的 `applied_releases` 保证中断重试和重复应用不增加内容。

### 全文检索修复与自动核验

保持当前库在核验期间稳定，避免同时发布。普通读取、搜索及核验不会改库。旧库正常恢复和首次入库时自动升级一次。只读使用的旧安装可先在副本上运行以下命令。重建需要容纳 SQLite 回滚日志和临时排序文件的空间。不要对签名快照、发布包中的数据库或旧链原件执行重建。

```powershell
$store = ".state/current-restore"
python scripts/archive_v2.py rebuild-search $store
python scripts/archive_v2.py audit $store --catalog catalog
if ($LASTEXITCODE) { throw "归档核验未通过" }
```

`audit` 默认检查对象内容和摘要、SQLite 快速检查、外键、来源投递、提取错误、检索键与逐条重算的检索文档。中文检索词逐一对照正文扫描与 FTS5 命中集合。可重复传入 `--probe` 替换默认词，使用至少三个字符的中文片段。失败返回非零退出码。文件缺失、对象校验失败、正文被清空和检索异常应调查处理，核验不会删除或隔离文件。

`--catalog catalog` 适用于恢复到当前最新版本的公开库。核对当前已应用链、三条流的清单摘要和跨流覆盖。加 `--github` 时通过已登录的 gh 只读检查远端资产摘要。原站空字幕计入 `subtitles_without_text`，未覆盖的视频及分 P 列在 `catalog.asr.uncovered` 与 `catalog.polished.uncovered`。这些是覆盖提示。润色稿按作品与声明分 P 数核验，不验证每一篇稿件的正文。

迁移时可以组合以下可选的只读对照输入。旧库基线必须是独立的 SQLite 副本，若已含全部历史增量则省略 `--baseline-delta`。否则按需重复提供旧增量清单，补充文件版本对照。结构化记录和评论仅与指定的旧数据库比较。早期 `biliyt.db` 通过 `--legacy-db` 单独核对原字段及其公开脱敏值。

```powershell
python scripts/archive_v2.py audit $store --catalog catalog --github `
  --baseline .state/previous/catalog.sqlite `
  --baseline-delta .state/previous-delta/ARCHIVE-V2-RELEASE.json `
  --legacy-db .state/original/biliyt.db > .state/acceptance.json
if ($LASTEXITCODE) { throw "请检查核验输出和标准错误" }
```

同版恢复验收可用 `python scripts/archive_v2.py view $store > .state/reference.json` 留存可信库摘要，再对另一个同版恢复库运行 `audit <目录> --expected-view .state/reference.json`。任一组摘要变化都会令检查失败。v0.2.2 增加 `comment_flags` 摘要。跨版本先核对历史记录、派生字段与检索差异，确认后再生成新版对照。

周巡检 `scripts/ops/vmz_audit.py --full` 对公私两库运行核心核验。有三流目录时，公开库还检查本地发布目录与覆盖情况。日、周巡检都只读检查采集端文档、公私库契约标记和 GitHub 上游 main 的契约文档。定时巡检不下载发布包，不依赖历史库，不执行修复。

### 上游契约检查和旧库升级

当前基准为 v0.2.2 之后的 `ec8eb00`。部署独立巡检脚本时，将 `scripts/archive_v2/contract_check.py` 和 `scripts/ops/vmz_audit.py` 一同安装到 `/opt/vmz-ops/`。检查器沿用服务器上已安装 archive 的基准。GitHub Contents API 请求原文，网络或读取失败才改用 raw 地址。报告中的 `contract.main.source` 为 `api` 或 `raw`。若成功取回的摘要不同，保留差异告警。两处均失败才标记不可用。

从 v0.2.2 升级后，公私库需要分别重建派生记录。公开投影策略从 2 升至 3，需在正常发布流程中重新核对映射。既有发布包保持原样。新检索键数量可能因共享评论区合并而减少，应按不同的目标、rtype、oid、rpid 核对，并单独比较历史观察数。旧版库只读核验会提示升级并跳过依赖新视图的检索对照。

```powershell
python scripts/archive_v2.py check-contract --upstream ../biliyt-archiver --online
python tests/contract.py ../biliyt-archiver
python scripts/archive_v2.py upgrade-contract $store
python scripts/archive_v2.py audit $store --baseline $previousCatalog
```

`check-contract` 省略 `--online` 时只读本地文档。巡检报告的 `contract.local` 对应采集机，`contract.main` 对应上游。仅归一化 CRLF 后核对 SHA-256。`changed` 表示内容不同，`unavailable` 表示无法核验，两者均使巡检返回非零，其他项目继续检查。核对标签、契约差异、实际写入和样本后再更新实现与固定摘要，禁止自动采纳新摘要。

`$store` 指向可写隔离副本，`$previousCatalog` 指向升级前只读的 catalog.sqlite。升级需留足数据库事务日志及 FTS 重建空间。成功后重复执行应返回 `updated=false`。空目录恢复旧基线、应用增量或首次入库也会自动检查。生产部署时需同步 archive 代码和巡检脚本，分别检查公私库。不要修改既有基线或清单。遇到未知契约标记先确认代码版本，禁止手工删除标记。

## 7. 验证

修改代码后至少运行：

```powershell
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
git diff --check
```

按改动范围验证：来源变化和脱敏、ASR/polished 增量与重放、`archive-v2` 原件与公开投影、发布中断和远端摘要、全新恢复及重复应用。`archive-v2` 专项测试为：

```powershell
python -m unittest tests.test_archive_v2 tests.test_archive_v2_release tests.test_archive_v2_publish -v
```

自动化测试完全离线。真实资料验证只写隔离目录；正式发布另需授权，并分别记录离线测试、真实恢复和正式增量结果。

旧库可在可写副本执行一次 `reindex-videos`，从已保存的视频记录刷新章节标题，无需重新采集。该操作会写入本地搜索索引，不改归档对象。请勿直接改动已发布的快照。

已在上游安装离线依赖时，在下游仓库运行 `python tests/contract.py ../biliyt-archiver`。先核对契约摘要，再用 v0.2.2 样本核对 44 个原件、同语言 SRT/VTT、按分 P ID 读取的扩展字段，以及私有库、内部还原库和公开还原库的“开场”检索。公开包另验脱敏与重复恢复。测试仅使用临时目录，不得发布样本。

### 2026-12-25 全文检索修复验收

从 2026-12-22 r2 公开基线和同日 r2 增量在空目录恢复。SQLite 3.49.1 快速检查、重建事务的 FTS5 自检和 SQLite 3.50.4 独立 FTS5 自检均通过。235,154 条检索文档按稳定标识比对，除去检索标题及正文中的 NUL 后与修复前逐条一致。七个已知异常词项各恢复两条命中，原命中全部保留。15 组内容摘要只有 `search` 变化。

原链 25,489 个文件版本全部保留，新链增加 122 个。逐条核对前一基线的 7,896 条结构化记录，包含两个历史文件中的 670 条主页快照。早期 SQLite 库 221,621 条记录逐字段核对通过。当前 23,516 个对象校验通过，三条发布链共 31 个数据分包的 GitHub 摘要匹配。原站空字幕 1 份，ASR 未覆盖 2 个视频或分 P，润色稿未覆盖 4 个。ASR 和润色稿只核对目录与发布摘要。本次没有发布、替换资产或部署服务器。

### 2026-12-26 上游 v0.2.2 契约验收

使用 2026-12-22 r2 公开基线及增量恢复库的隔离副本，以已修复 FTS 的旧目录库为历史对照。核对 25,611 个文件版本、23,516 个对象、17,379 条结构化记录、221,523 条评论观察及早期 SQLite 的 221,621 条记录。另对 335 个历史主页快照 ID 核对成对文件和统计，带时间的版本均有对应统计记录。没有重写原始文件或历史发布。

直接调用上游 v0.2.2 字幕和 Markdown 解析器复算。1,908 份 SRT 和 271 个专栏版本与新派生文本逐条一致。187 条字幕正文改变，恢复 257 行纯数字文本。271 份原 JSON 正文均保留。2,457 个有效配图版本均有关联。原站字幕 `BV18L4y1E7qs_p2` 仅 34 字节，无有效台词。

12 个历史视频评论包中，659 条原回复带有 oid 和 rtype，旧索引遗漏了 oid。用原回复和上游 BV 转换函数交叉验证了修正。659 个修正后标识均可检索，其中 649 个已存在。合并 649 个重复评论键与 12 个重复评论包键后，FTS 文档由 235,154 条变为 234,493 条。历史观察仍全部保留。

全量测试 241 项通过，archive-v2 专项 28 项通过，上游 44 个样本原件往返通过。上游 main 和本地 v0.2.2 的契约摘要相同。只读检查生产环境时，采集端文档与固定摘要不同，公私库都尚未写入新版标记。本次未在生产部署或发布。

### 2026-12-26 上游 ec8eb00 契约验收

在 v0.2.2 真实公开恢复库的隔离副本验证。221,523 条原始评论观察中，按平台、目标、rtype、oid、rpid 分组得到 133,406 个不同身份。其中 84,125 个身份有多个载体，合并后评论检索键从 217,531 个变为 133,406 个，全部检索文档从 234,493 条变为 150,368 条。未删除历史观察。

使用上游实际解析器独立复算 271 个专栏版本，6 个版本补回旧渲染遗漏的文字。另有 109 个动态版本的派生正文变化，字幕正文无变化。历史主页以快照 ID 识别出 335 组。全量测试 245 项、archive-v2 专项 28 项通过，跨仓校验覆盖原有 44 个文件及新增历史结构样本。

生产日巡检在 10:20 通过 GitHub Contents API 读取到 ec8eb00 对应摘要。此次仅更新生产巡检的获取方式，生产 archive 仍按 v0.2.2 验证，采集端与上游主分支的差异分别报告。
