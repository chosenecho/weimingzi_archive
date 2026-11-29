# 发版与维护流程

需要 Python 3.9+ 标准库；发布另需已登录的 `gh` CLI 和可写本仓库 Contents 的凭证。恢复与离线测试不需要 `gh`。两个创作者固定为 `bili_23191782`、`yt_wujixuanshi`。

- ASR 上游：[qwen3-asr-pipeline](https://github.com/chosenecho/qwen3-asr-pipeline)。基线默认目录 `C:\WorkSpace\asr`。
- 归档上游：[biliyt-archiver](https://github.com/chosenecho/biliyt-archiver)。基线默认目录 `C:\WorkSpace\bli-youtube`，历史下载源 `D:\bili_yt_dl`。
- 润色上游：通用双 Agent 润色引擎。基线默认目录 `C:\WorkSpace\润色`（读取 `.data/state.db` 与 `.data/output/`，并结合本仓库 `catalog/asr_*.csv` 关联 `video_id`、完整标题与时长）。
- ECS 增量入口默认读取 `/opt/qwen3-asr-pipeline` 与 `/opt/biliyt`。其他目录通过 `--asr-root`、`--biliyt-root` 指定。完整参数以各入口 `--help` 为准。

## 1. 首次升级：初始化已发布摘要

现有四版 v1 manifest 保持原样。`catalog/releases.json` 用其真实 SHA-256 建立恢复链。随代码新增的两个 `catalog/items_*.jsonl` 初始为 `initialized: false`，表示尚未从已发布内容取得实体指纹；它不表示归档为空。

先用当前恢复器，将两条已发布链完整恢复到一个独立目录，然后生成摘要：

```bash
python scripts/restore.py --preset full --dest ./_published_baseline
python scripts/package_delta.py --bootstrap-from ./_published_baseline
```

迁移会检查恢复状态、manifest 摘要、完整范围和已恢复文件，准备全部选中流成功后才写入实体索引。它只读取已恢复资产，不扫描实时上游来推定发布水位。恢复后保留状态文件及 data 内容，直接进行迁移；迁移不依赖下载缓存中的 manifest 副本。状态文件不是签名证明，不要把手工改动过的恢复目录当作已发布原件。随后审阅并提交这两个 JSONL；正常发布要求工作区干净且本地与远端 main 一致。

另有显式选择 `--allow-uninitialized-index`：将当前可用内容作为完整的新增/更新重新发布，再建立摘要。这会增加一版可能较大的增量。默认运行会阻止未初始化摘要直接进入正式打包；`--dry-run` 允许预览重新发布范围。也可以用新的完整基线重新建立摘要。

## 2. 基线：先打包审阅，再发布

基线打包会写入 `release_dist/<tag>/`，其中 `metadata/` 是待发布目录副本。`--update-repo-metadata` 现在只提示该副本位置，正式 Git 目录由发布事务推进。

```bash
# ASR 基线
python scripts/package_asr.py package --tag auto --update-repo-metadata
python scripts/package_asr.py publish --tag <asr-base-tag> --skip-package --clean

# 多平台归档基线
python scripts/package_archive.py package --tag auto --update-repo-metadata
python scripts/package_archive.py publish --tag <archive-base-tag> --skip-package --clean

# 润色精校基线（导出 `# 标题` Markdown + 轻量脱敏 `polished.db`）
python scripts/package_polished.py package --tag auto --update-repo-metadata
python scripts/package_polished.py publish --tag <polished-base-tag> --skip-package --clean
```

将示例标签替换成打包输出的真实标签。发布前检查资产清单、`CHANGES.jsonl`、暂存 SQLite 和 `metadata/`。不要先把暂存目录手工复制到 Git 正式目录。发布命令会自行提交并推送已核验版本的目录。

`publish --draft` 只创建并验证草稿资产，保留本地事务与暂存内容，不推进正式目录。公开该版本需显式续跑：

```bash
python scripts/package_asr.py resume --tag <asr-base-tag>
python scripts/package_archive.py resume --tag <archive-base-tag>
python scripts/package_polished.py resume --tag <polished-base-tag>
```

存在未完成草稿时，应先完成或人工核对该事务，再启动新发布。`--clean` 只在事务完成后清理；自定义输出目录会保留，避免递归删除错误目录。基线打包期间如果同一流的发布链已变化，应重新基于当前链打包；另一流的更新会在发布时合并保留。

## 3. 日常增量

增量按已发布实体指纹检测新增与更新，包括已有 ASR 重转录、后补字幕、旧内容修订，以及无新视频时新增的评论。抓取时间、播放/点赞等计数噪声不触发发版。共享 ASR 输出路径保留多个实体关系，资产按路径去重。

```bash
# 预览：不发布、不更新正式目录，仍会创建并清理临时输入快照
python scripts/package_delta.py --dry-run

# 本地打包、校验和离线还原冒烟；保留正式目录
python scripts/package_delta.py

# 完整发布：会创建 Release、提交并推送正式目录
python scripts/package_delta.py --publish

# 仅续跑指定未完成事务，不重新打包
python scripts/package_delta.py --resume <delta-tag>
```

ECS 上可继续使用 `systemd/weimingzi-publish.{service,timer}`。首次启用新代码前完成摘要迁移；定时任务不会自动选择全量重发。正常 `--publish` 先对账未完成事务，再同步 main 和检测新变化；无变化时不产生空包或统计累加。

## 4. 发布顺序与中断恢复

三条入口共用发布状态机，跨进程锁避免同时修改目录。顺序为：

1. 固定标签、父提交、资产摘要和待提交目录副本。
2. 创建或复用同一 draft；按名称、大小与 SHA-256 补齐资产。
3. 重新核验远端资产并公开 Release。
4. 应用目录副本，提交并推送 main。
5. 确认远端已包含本次提交，标记完成后清理暂存包。

Git 与 Releases 没有共同原子事务。正式索引只引用已公开且已核验的版本；公开资产尚未写入 Git 的窗口通过续跑补齐。远端已成功、本地响应丢失时，会查询实际状态，避免重复上传、重复公开或重复提交。

本地事务记录位于 `.state/publish/<id>.json` 与同名目录下的 `metadata/`。故障时保留它们和暂存资产，再运行原发布命令或显式 `resume`。远端 main 前进时，续跑核对发布链与本事务修改的元数据路径；无交集的快进可自动整合，远端已包含本次发布提交时直接确认完成。发布链或元数据冲突、用户独立修改目录、暂存资产变化、已公开资产不匹配时会停止并保留现场；先核对差异，勿删日志后换标签重发。整合过程保留检查点，不强制推送。

日志不是内容归档的唯一来源：Git manifest、Release 控制文件和 `CHANGES.jsonl` 保留审计证据。但自动 `resume` 需要本地日志、资产和目录副本。日志丢失时，应从已公开链完整恢复内容、核对孤立 Release 与当前 Git 链，人工重建目录与摘要；此情形没有自动远端重建日志命令。备份 `.state/` 可缩短恢复时间，备份中不应加入认证信息。

## 5. 固定输入与导出

数据库通过 SQLite backup 复制；文件先复制到固定输入区，再用于打包、摘要和目录生成。复制前后检查 WAL 可见的数据库逻辑摘要、文件集合、大小、时间和内容摘要；发现源变化就中止本轮，重新运行准备快照。全量发版会同时占用输入副本、导出数据库和压缩包空间，入口输出文件体积估算，数据库备份另计。

`create_snapshot(..., lock=...)` 可与上游写入方共用锁，锁覆盖发现、备份、复制和复核。默认 CLI 没有与上游约定同一把锁，因此标记为 `verified-observation`；这是前后观测校验，不是跨数据库和文件系统的原子快照。仅等上游锁空闲也不提升该保证。

归档源优先、历史源补缺，文件和数据库采用同一取舍，FTS 从选中记录重建。数据库显式创建允许表列，运行记录不导出；JSON 先按字段清理，再对所有导出字符串和文本文件扫描。图片保留原字节。未知扩展名不打包，符号链接和路径越界报错，原始音视频不进入资产。文本检测命中时保留原始输入，修改导出规则并重新打包，不跳过校验发布。

## 6. 恢复行为与验收

在线 `latest` 从默认分支读取恢复索引，并校验 manifest pins、base/parent/sequence；没有索引的旧仓库回退完整分页。内容日期只用于描述，不决定增量先后。新生成的 v2 Release 需使用本次升级后的恢复器；现存四版 v1 继续可读。

恢复状态在 `<dest>/.weimingzi-restore.json`，记录已应用版本、范围和进行中的操作。部分 preset 或分组恢复不代表 full。显式增量要求先恢复匹配范围的前驱；离线单独保存增量时会标记不完整。文件先暂存并检查路径归属，SQLite 合并采用事务；中断后用相同版本和范围重放。没有共同文件/数据库事务，因此应保留状态文件和下载缓存。

```bash
# 离线回归：临时样本，不创建真实 Release 或 Git 提交
python -m unittest discover -s tests -v

# 预览在线链，仅下载控制元数据
python scripts/restore.py --preset full --list

# 在线小范围验收（会下载实际数据）
python scripts/restore.py --modules asr --preset light --groups yt_wujixuanshi --dest ./_verify_tmp
python scripts/restore.py --modules archive --preset light --groups yt_wujixuanshi --dest ./_verify_tmp
```

核验范围包括历史补档、超过一页 Release、v1/v2、各 preset、发布中断、真实 SQLite 合并和回滚、评论空集合替换、FTS 去旧、敏感字段与未知表隔离，以及两源冲突。`search_fts` 使用 FTS5 trigram，测试检索词至少三个字符。
