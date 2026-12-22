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

已在上游安装离线依赖时，在下游仓库运行 `python tests/contract.py ../biliyt-archiver`。用 v0.2.1 样本核对 44 个原件、同语言 SRT/VTT、按分 P ID 读取的扩展字段，以及私有库、内部还原库和公开还原库的“开场”检索。公开包另验脱敏与重复恢复。测试仅使用临时目录，不得发布样本。
