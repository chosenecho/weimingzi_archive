# 维护手册

归档命令在仓库的 `archive/` 下运行。使用 Python 3.10+ 标准库即可。以下示例中 `../downloads` 包含平台目录，`../library` 包含 `catalog.sqlite` 和 `馆藏/`。交付根、馆藏根和输出根应相互独立。

## 使用公开资料

从 [GitHub Releases](https://github.com/chosenecho/weimingzi_archive/releases) 选择所需批次。仅看目录时打开该批的 `catalog.sqlite`。从最新批次的 `MANIFEST.json` 沿 `parent` 回到 `base`，按基线和后续增量的顺序将各批 ZIP 解压到同一空目录，保留包内的 `馆藏/` 路径。每一批的校验和及清单分目录保存。只把最后一批的目录库放到 `馆藏/` 旁。已收藏过前几批时只需补其后的包。请勿混用历史发布链或本地工作库。

```powershell
python -B archive.py status ../library
python -B archive.py verify ../library --id BV1ZA411H7oy --part P2 --role subtitle
python -B archive.py restore ../library ../output --id BV1ZA411H7oy --part P2 --role subtitle
```

`status` 统计目录里的登记项。`verify` 才会检查实际文件。`restore` 保留来源目录布局，适合需要原始相对引用的场景。目标已存在且内容相同会跳过，内容不同则停止。

## 接收本地交付

```powershell
python -B archive.py receive ../library ../downloads --progress
python -B archive.py verify ../library --progress
```

同卷保存大文件时可显式使用 `--link-media`。它让两个路径共享同一文件。原地编辑或磁盘损坏会影响两个入口。独立保管需另行复制到可靠存储。

只需要补件时，可把以下示例换成实际文件键，保存为 UTF-8 JSON 数组。文件名区分大小写，分隔符使用 `/`。

```json
["bilibili/bili_23191782/样例 [BVdemo_p2].zh-CN.srt"]
```

```powershell
python -B archive.py receive ../library ../downloads --only ./batch.json
```

本地清单为可选项。若来源内容可能在大小和时间戳不变的情况下被改写，对相应文件使用 `--rehash`。

## 异常处理

- 退出码 `0` 表示命令正常结束。`2` 表示需复核的项目或命令参数错误。`1` 表示操作停止。正常结果在标准输出，错误与进度在标准错误。
- 接收中断后按原参数重试。经核对可复用的落盘文件计入 `recovered`。遇到内容冲突、临时文件或未登记文件时保留现场，单独核对。
- `damaged` 表示文件缺失或摘要不符。`unregistered` 表示实际文件未经登记。`warning` 提示识别异常。
- 若 SQLite 报告数据库被锁定，先结束长事务，再重试。不要手动删除数据库日志。`.writer` 只用于写锁，进程退出时由操作系统释放锁。
- 移动整个馆藏时停止写入，将目录库和全部文件一起保留。丢失目录库会失去原始路径映射。

## 分发与回归

公开发布单独进行。分发前检查包内文件、数据库、清单及附件名，不公开音视频、原始下载请求参数、本地路径、凭据、内部地址和运行记录。公开副本的校验和以实际发布字节为准，不公开私有与公开摘要的映射。核对新标签和目标提交，禁止用覆盖旧资产的方式重试。

```powershell
python -m compileall -q .
python -B -m unittest discover -s tests -v
```

单元测试使用隔离样本。正式交付另行核对完整解压、逐件摘要、按源路径取回及远端附件。

## ECS 独立部署

以下路径对应仓库根目录下的 `deploy/` 服务文件。上游环境独立使用 Python 3.12 和自身锁文件。归档环境使用系统 Python 3.10+ 标准库。两个服务及系统计时器只管理本项目。

1. 核对 [biliyt-archiver 的 main](https://github.com/chosenecho/biliyt-archiver/tree/main) 的完整提交号。导出该提交到 `/opt/wmz-collector/releases/<提交号>`，安装与其 `uv.lock` 一致的独立 `venv`，检查依赖与 `biliyt sync --help`，再将 `current` 指向该版本。归档的六个模块 `receipt.py`、`delta.py`、`filing.py`、`library.py`、`privacy.py` 和 `storage.py` 放在独立的 `/opt/wmz-release/`。安装服务前保留原始资料，将本项目旧的采集和发布服务及对应计时器停用并屏蔽。试跑、历史暂存和旧发布状态单独隔离，禁止放入交付目录。
2. 仅首次接入时，核验公开基线并在仓库根运行 `python deploy/thread_index.py <已解压的基线根目录> <新文件路径>`。将结果和公开目录分别安装为采集数据根 `/var/lib/wmz-collector/` 下的 `.state/threads.json` 和 `baseline.sqlite`。采集认证文件单独放在受限的 `auth/` 内，仅留给采集服务。用上游虚拟环境运行 `deploy/init_collector.py`，不复制历史运行状态。现有基线索引仅适用于本次基线。
3. 安装 `deploy/wmz-*.service` 和 `deploy/wmz-*.timer` 后执行 `systemctl daemon-reload`。手动运行 `wmz-collect.service`。用同一上游环境运行 `deploy/reconcile.py` 逐页核对首次清单，结果在采集数据根的 `.state/` 内。此脚本复用已完成的单项结果。再次核查前先单独留存旧结果。只对照本轮交付清单。其他批次独有的记录不自动计为缺项。
4. 正式交付目录固定为 `/var/lib/wmz-collector/downloads`，由新部署的 biliyt 独立写入。首次采集从空目录开始。发布数据根为 `/var/lib/wmz-release/.state/live`，目录及上级只授予读取端路径穿越权限，私有文件使用 `umask 077`。首次运行 `python3 -B delta.py /var/lib/wmz-collector/downloads <发布数据根> --seed <基线库> --thread-index <评论区索引>`。后续均不再指定初始化参数。已有公开增量时应从已确认的发布状态恢复，避免重新生成已发布批次。
5. 配置单独的只读 SSH 账号 `wmzfeed`，密钥强制命令为 `deploy/export-batch.sh` 安装后的绝对路径，使用 `restrict`。家目录、公钥和脚本由管理员持有。仓库 Actions 密钥 `WMZ_FEED_SSH` 包含 `host`、`known` 和专用 `key`。不得使用个人 SSH 密钥。先手动触发工作流并勾选只校验，通过后取消勾选进行实际发布。
6. 在 ECS 上用 `python3 -B delta.py /var/lib/wmz-collector/downloads <发布数据根> --ack-only` 核实公开附件。再对同一交付目录运行一次常规命令，确认未重复出包。每次只处理一个待发批次。确认完毕后运行 `systemctl enable --now wmz-collect.timer wmz-delta.timer`。

采集服务把宿主机的 `auth/` 只读挂载到服务内的 `/run/wmz-collect-auth-source`，每轮以 0600 权限复制 `bilibili.txt` 到独立运行目录。原配置路径在服务内指向该副本。服务退出时 systemd 回收两个运行目录，回写不会保留。更新凭据时只更新宿主机原件。部署后检查服务内源挂载只读、工作副本可写，并核对退出后原件摘要未变、运行目录已回收。

## 归档审计

失败报告的 `stage` 标明检查环节，`errors` 只输出固定诊断。若交付未完成，审计会检查最近采集报告是否出现认证文件只读错误。最近报告可能来自上一轮，排查时应比对任务时间。不要把原始异常、路径或上游响应写入审计报告。

将 `archive/audit.py` 和 `deploy/vmz_health.py` 置于 `/opt/wmz-release/`，与归档模块一起部署。安装 `deploy/vmz-audit-*.service` 和 `deploy/vmz-audit-*.timer` 后执行以下命令。计时器使用 ECS 的北京时间。

```sh
systemctl daemon-reload
systemctl enable --now vmz-audit-daily.timer vmz-audit-weekly.timer
systemctl start vmz-audit-daily.service
systemctl start vmz-audit-weekly.service
python3 -B /opt/wmz-release/vmz_health.py
```

| 任务 | 执行时间 | 检查范围 |
| --- | --- | --- |
| 日审 | 周一至周六 10:20 | 新采集报告与交付摘要、公开基线与评论区索引、累计目录、待发包和最近确认的 GitHub Release 附件 |
| 周审 | 周日 10:20 | 包含日审项目，另核对公开基线和各次增量的附件元数据，按顺序重放变更，逐件对照当前及留存记录 |

审计使用系统 Python 和标准库，只读访问采集与发布数据。远端检查比对 GitHub 提供的附件状态、文件名、大小与 SHA-256，不重复下载所有 ZIP。基线的附件摘要集合固定在 `audit.py`，更换基线需要独立验收新的公开资料。审计不会触发采集或发布，也不检查其他项目的完成情况。

日审、周审和最近一次结果分别写入 `/var/lib/wmz-audit/` 下的 `daily.json`、`weekly.json`、`latest.json`。健康检查只汇总新采集、新发布和两项归档审计。出现异常时先检查报告中的 `errors` 和对应服务日志。网络失败会报告核验失败，不能据此推断资料已经丢失。`changes_since_publish` 表示采集后新增或发生变化的文件数，可能只涉及主页刷新。`pending` 单独列出尚未确认的已封存批次。

## 运行与中断

采集每小时检查 B 站。普通归档和转写均在北京时间每周日 08:30 开始汇总，各自最多生成一个新批次。普通归档比较最近成功交付与上次已确认的目录，同一路径取当前版本。转写汇总当时已完成且未发布的成品。迟到或补采的资料随下一批交付。只有主页刷新或没有新增资料时，普通归档不发包。转写没有成品时也不发包。检查时间不决定资料日期。采集失败时检查上游运行报告，成功重试会清除未完成标志。不要手动绕过该标志。

升级时先备份并移出旧的 `/etc/systemd/system/wmz-collect.service.d/dispatch.conf`，确认 `systemctl show wmz-collect -p OnSuccess` 为空。安装 `wmz-delta.timer`、`wmz-asr-weekly.service` 和 `wmz-asr-weekly.timer`，同步更新 worker 和 dispatch 脚本。执行 `systemctl daemon-reload`、`systemctl enable --now wmz-asr-weekly.timer wmz-delta.timer` 及 `systemctl restart wmz-delta.timer`，用 `systemctl list-timers wmz-delta.timer wmz-asr-weekly.timer` 确认两者的下次时间。两项定时器都允许关机后补跑。

## ECS 触发两类增量发布

将 `deploy/dispatch.py` 安装到 `/opt/wmz-dispatch/`，将同目录的 `wmz-dispatch.service`、`wmz-dispatch.path`、`wmz-dispatch.timer` 安装到 systemd 系统单元目录。执行 `systemctl daemon-reload` 和 `systemctl enable --now wmz-dispatch.path wmz-dispatch.timer`。两个工作流只接受 main 上的 workflow_dispatch。

仅为本仓库签发 Actions 读写权限的细粒度令牌，保存在 ECS 的 `/etc/wmz-dispatch/token`，目录权限 0700、文件权限 0600。到期前替换令牌。ECS 请求只携带分支和运行模式。GitHub 托管运行器仍经原有受限 SSH 通道取件，使用本次运行的 GITHUB_TOKEN 写 Release。

任一待发包落盘即唤醒服务。每五分钟复查回执，没有包时不发送请求。相同包在十五分钟内不重复派发，仍在运行的任务最长等待两小时。失败保留原包。普通归档按远端附件核对，ASR 按包摘要确认，均不以触发成功作为已发布依据。用 `journalctl -u wmz-dispatch.service` 核对运行编号。遇到 401 或 403 先检查令牌期限、仓库范围和 Actions 权限。

验收时在 ECS 执行 `python3 -B /opt/wmz-dispatch/dispatch.py --draft-test archive` 或将末尾参数改为 `asr`。测试模式只校验现有交付，用合成样本创建草稿、回读并删除，禁止公开和确认生产包。

采集服务通过 `receipt.py` 调用固定的 biliyt。私有 `delivery.json` 记录新采集目录的文件摘要和成功运行编号。采集前核对目录，采集后检查新报告的目标、运行编号和错误数。发布服务按清单核对每个文件，禁止直接搬入历史快照、备份、外部文件或文件链接。外部改动、意外中断或清单丢失时先对照最近成功交付和备份核实原件，保留未登记文件并隔离，不能用当前目录直接重签清单。完整备份须同时保留采集目录和与之配套的交付清单。

传输中断时保留 `pending/` 与同一标签，重跑工作流。若附件名、大小、摘要或草稿身份有冲突，停止自动操作并比对清单。GitHub 上已有同一批时，ECS 下一次检查会核验并接续。最新 `catalog.sqlite`、`state.json`、待发目录和已确认的清单应一起备份，仅在停止写入后复制。采集凭据、状态和运维日志不进入公开包。

## Release 说明

使用 `archive/release_notes.py` 的共同排版。正文从 README 的警告开始，依次写本批概览、收录明细（增量写变更记录）、下载与使用、清单与校验。基线说明各平台的覆盖范围和计数单位。

普通增量按平台、账号、类型和作品标识归组，对照此前各批目录，分列新增作品和已有作品更新。新增作品列出发布日期、类型和标题，无标题动态尽量摘录原文并附原链接。已有作品说明补充或更新了哪些资料，例如补充中文字幕、更新评论快照。同一内容的多种格式只写一次。主页、共用图片和登记表不列为作品，逐文件记录保留在 `CHANGES.jsonl`。

ASR 增量逐条列出作品发布日期、标题、视频标识和时长。表格过长时保留总数并注明未展开的项数。发布前复核 GitHub 渲染结果，避免把平台账号提及为 GitHub 用户。

## ASR 增量发布

北京时间每天 08:03 检查 B 站新作品，YouTube 采集关闭。日常任务只生成成品并标记 ready。周日 08:30 由独立服务调用 `worker.py --weekly` 汇总成品，封包后通知 GitHub Actions。超过交付上限时保留队列并报错。手动触发默认只验证。只有 `verify_only` 与 `draft_test` 均关闭时才允许正式发布。ASR 增量不占用普通归档的 Latest。

发布前重新核对公开 ASR-INDEX.csv。仅允许同一待发包续传，附件不一致时停止。公开后逐件回读校验，通过受限取件通道按包摘要确认。调度程序收到回执后调用 `worker.py --ack-only`，只确认原包，保留后来完成的资料供下周汇总。旧参数 `--seal` 也只确认回执。

待发目录与封存目录可位于不同挂载点。程序先在封存目录写入并核对包的大小和 SHA-256，再提交发布记录，最后移除待发包。中断时保留原包和回执重试，已核验的同名封存包可复用。若同名包内容不同，保留两份文件并排查，禁止覆盖或清空队列。若公开基线更换，先暂停工作流并核对双方索引和启用时间。

### 更新转写服务

1. 从千问 Server 仓库检出已验证提交，沿用现有应用名、端点标签、语言和密钥配置，在仓库根目录运行 `modal deploy -m deploy.modal_jobs`。不要从运维目录生成服务端源码。
2. 在转写服务目录的 `upstream/` 克隆千问 Pipeline，固定已验证的提交，按仓库说明创建虚拟环境。转写和回执处理共用 `upstream/.venv/bin/python`。由 systemd 为转写服务加载独立配置 `/etc/wmz-asr/modal.env`，目录和文件均归 root 所有，权限分别为 0700 和 0600。凭据不入库。检查 FFmpeg、FFprobe 以及命名端点 `modal`。
3. 确认没有运行中的任务或待发包后，将 `deploy/asr/` 的两个脚本和归档接收模块部署到服务目录。将 `10-upstream.conf` 安装到 `wmz-asr.service.d/`，重载 systemd。切换前保留旧程序和配置。回退时同时恢复匹配的服务、客户端和接收端，隔离未确认包。
4. 在独立测试目录运行真实媒体，验证成品、分包取回摘要及回执。生产重试保留原任务库。遇到时间越界或时钟不连续，在 Pipeline 核查证据，禁止修改正文、裁剪时间或绕过校验。
