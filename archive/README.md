# 原始资料归档

> [!WARNING]
> **免责声明与二创警告：使用该项目二创，不获得任何人的授权。**
>
> - 本项目只做公开内容的个人检索与资料备份。仓库里的 [MIT 开源协议](LICENSE) **只管脚本和说明文档本身**，不管里面收录的视频、音频、视频文案、字幕、弹幕、图文、图片和评论（具体权利归属见 [`CONTENT-RIGHTS.md`](CONTENT-RIGHTS.md)）。
> - **使用该项目二创，不获得任何人的授权**（包括原作者/权利人、第三方素材权利人、原平台以及本仓库维护者）。如果你想拿这些内容去做剪辑、二创、转载、配音、商用或训练模型，必须自己向对应权利人申请授权，并自行承担一切法律与平台风险。
> - 本项目维护者不对任何二创行为作背书或担保，也不承担任何连带责任。

这个目录可以单独取出使用。需要 Python 3.10 或更新版本，检索功能使用 Python 自带 SQLite 的 FTS5 和 trigram 分词器。[本机发布演练](#本机发布演练)使用隔离的 HTTP 服务。读者按需下载公开资料无需登录。仅维护者上传时需要 GitHub CLI。

- [离线格式和手工恢复步骤](FORMAT.md)
- [原创软件许可](LICENSE)
- [第三方作品与归档内容的权利](CONTENT-RIGHTS.md)

## 公开资料下载

在本目录运行。用仓库推荐目录中的版本标签和清单 SHA-256 设置 `$tag` 与 `$digest`。下例预览一条投稿的音轨，移除 `--plan` 后按需下载。也可以用 `--file` 后接完整文件键，或用 `--all` 恢复全部公开资料。

```powershell
python -B public_release.py --tag $tag --digest $digest --output ../../recovered --object BV1ZA411H7oy --role audio --plan
```

同一作品的音视频和其他资料共用同一快照。过大的视频以多个字节段存入 TAR 卷。程序按清单顺序读取并自动还原，不需要手动拼接 TAR。脱敏文件恢复为公开副本。输出位于指定目录下的 `downloads/`，已有同名文件内容不一致时停止。

## 全库基线与本地回读

在本目录用 Python 3.10+ 执行。输入为两个目标所在的标准下载根，第二个参数为独立的空工作目录。工作区上限为 16 GiB，启动时至少留出 36 GiB。未封版的本地执行不会登记推荐版本或访问远端。

```powershell
$revision = git rev-parse HEAD
python -B baseline.py ../../downloads ../../work/baseline archive-base-2026.12.28 --revision $revision --jobs 3 --verify
```

不加 `--verify` 只冻结，按全局布局计算原件、公开件、段和卷的 SHA-256。可传 `--inventory` 指定本地 JSON 盘点表，键为相对下载根的路径，值为字节数和纳秒级修改时间组成的数组。每批最多 6 卷、9.25 GiB，跨卷文件不跨批。中断后保持程序版本、输入、标签、环境和工作目录不变，重复原命令。已完成的批次按指纹和回执复用，未完成批次重新计算。若进程被强制终止留下临时目录，先核对剩余空间，程序不会清理上次的未知残留。

工作目录中的 `frozen.json` 固定清单摘要，`control/<标签>/` 包含五件控制附件。`--verify` 逐批写入独立临时目录、回读并比对冻结结果，只清除本次刚生成且校验通过的验证临时卷。全部完成后写 `verified.json`。改用 `--keep 7` 可在工作目录保留第七批数据卷。存在同名输出时拒绝覆盖。私有台账、回执、临时目录及整个工作区均不得公开。正式分发还需要全部已验证卷，不能单独发布控制附件。

以下 PowerShell 示例在本目录运行。示例用 `../../work/` 表示使用者指定的独立工作位置。实际使用时将变量换成自己的路径。数据、工作报告、临时副本、检索库和分卷都放在 Git 工作区之外。为方便演示，标签使用样本日期，不表示已有正式发布。

## 读者如何查找和恢复

本地存储 `$store` 下按版本标签放置文件。离线镜像要保留可信的 `catalog/releases.json` 和目标版本引用的所有卷。没有版本登记时，对每个读取命令同时传入 `--tag` 和独立保管的 `--digest` 即可固定快照。程序不需要原始采集工具、账号、历史工作库或网络。

```powershell
$store = "../../work/store"
$out = "../../work/recovered"
$tag = "archive-base-2026.12.28"
python -B archive.py versions --store $store
python -B archive.py show --store $store --tag $tag
python -B archive.py catalog --store $store --tag $tag --output "$store/browse"
python -B archive.py list --store $store --tag $tag --id BV1ZA411H7oy_p2 --type audio
```

打开 `$store/browse/README.md`。按平台、年份和栏目找到作品，进入分 P 可查看语言、大小、脱敏标识、源版本和具体分卷。目录中的附件链接指向整卷。跨卷文件须取齐各段。选择恢复可少读无关数据。目录只能写入存储根下的新目录，其他版本可以改用不同目录名。

### 先预览，再恢复

```powershell
python -B archive.py restore --store $store --tag $tag --output $out --id BV1ZA411H7oy_p2 --type audio --plan
python -B archive.py restore --store $store --tag $tag --output $out --id BV1ZA411H7oy_p2 --type audio
python -B archive.py verify --store $store --tag $tag --output $out --id BV1ZA411H7oy_p2 --type audio
```

预览列出版本和摘要、路径、所需卷、可复用字节、按段最小读取量、整卷回退成本、可用空间和冲突。`related_not_selected` 列出本次未选的关联文件。指定 `--id` 时包括该对象下的分 P 和共享材料，否则仅列直接同组文件。列出这些路径不会多读一卷。

默认保留 1,024 MiB 空闲，可用 `--reserve-mib` 调整。`space_sufficient` 按当前可用量、需新增的文件字节和预留量估算，冲突和缺卷须另外查看。`read_bytes` 记录本地读取的逻辑字节，包括压缩卷的整卷验算和解压。它不能代替网络流量统计。

| 需求 | 选择条件 |
|---|---|
| 整稿、分 P 及已关联的共享材料 | `--id BV1ZA411H7oy` |
| 只要 P2 的一类字幕 | `--id BV1ZA411H7oy_p2 --type subtitle --language ai-zh` |
| 全站字幕和弹幕 | `--type subtitle --type danmaku` |
| 独立音乐及关联材料 | `--id au3003984`，只要音乐文件再加 `--type music` |
| 已知评论区引用的本地图片 | `--id 1:331275554 --type image`，证据另用 `--type evidence` |
| YouTube 评论正文和状态 | `--platform youtube --type comment --type comment_status` |
| 指定一个原相对路径 | `--path bilibili/bili_23191782/audio/au3003984/au3003984.json` |
| 整个快照，包括未归组文件 | `--all` |

同一选项的多个值取并集，不同条件同时满足。平台和目标可用 `--platform`、`--target` 限定。无筛选条件时要求显式全选。未指定版本时使用本地最近登记。要恢复旧版本，请给出原标签并使用另一个干净目录。

```powershell
python -B archive.py verify --store $store --tag $tag --volumes
python -B archive.py restore --store $store --tag $tag --output $out --all
python -B archive.py verify --store $store --tag $tag --output $out --all
```

恢复到 `$out/downloads/<平台>/<目标>/<原相对路径>`。文件名和字节以本版文件表为准。所有成品按长度与 SHA-256 复核，同名不同内容时停止。保持输出目录由单个进程独占，中断后重跑同一命令。跨卷文件会复验 `.archive-restore/` 的已完成段。全选核验额外列出多余路径，不自动清理。仅选择部分未压缩数据段时，工具核对相应段与整文件。要验证所有卷及填充区，另跑 `verify --volumes`。

### 从恢复目录检索

```powershell
$db = "../../work/search.sqlite"
python -B archive.py index --store $store --tag $tag --output $out --db $db
python -B archive.py search --db $db "哲学" --limit 10
python -B archive.py search --db $db "未明子" --kind subtitle --kind video
```

可检索 `video`、`subtitle`、`audio`、`dynamic`、`article`、`comment`、`youtube_comment` 和 `community`。此处 `audio` 指独立音乐的标题与简介。搜索不转写音视频。一个或两个字符的查询使用字面匹配。命中包含版本、对象、文件键、正文片段和可用的页面地址。

部分恢复时 `coverage` 列出本地缺少的检索来源。有时间轴但无正文的字幕保留空记录，路径单列在 `coverage.empty_subtitles`，时间码和序号不参与检索。无法识别时间轴时会停止建库。新增正文后指定新的数据库路径重建，旧索引留给原使用者处理。

## 维护者如何接收资料

输入只允许 `downloads/bilibili/bili_23191782`、`downloads/youtube/yt_wujixuanshi`。维护者应确保上游已停止写入。无需其他采集目录、数据库或账号。第三目标、运行目录、临时文件和无法安全识别的附件会分别报告。文件身份使用平台、目标与完整相对路径。作品身份独立记录。评论区、图片来源、独立音乐登记和所有可用引用均再做核对。

```powershell
$source = "../../incoming/downloads"
$work = "../../work/scratch"
$batch = "../../work/keys.json"
python -B archive.py audit --downloads $source --work $work --defer-media --report "../../work/inventory.json"
python -B archive.py audit --downloads $source --work $work --include $batch --report "../../work/checked.json"
python -B archive.py build --downloads $source --work $work --include $batch --store $store --tag $tag --report "../../work/base-report.json"
```

- `--include` 读取 UTF-8 JSON 字符串数组，每项为相对 `downloads` 的完整文件键。省略时接收整个根。选择某些路径创建的基线只对所选文件完整。`--defer-media` 仅用于审计，仍查视频和外置音轨的容器信息，暂缓整文件摘要，不能据此生成版本。
- `--report` 要求使用新文件名。私有报告可用文件键原样 UTF-8 字节的 SHA-256 对照处置原因。完成文件数等于原样、脱敏、排除和待处置四项之和，临时文件另计。`blocked` 表示存在待处置文件或关系错误，程序返回非零。先核查原件、登记和公开副本，再重新接收。
- 通过的原件保持原有相对路径与字节。清除签名下载地址、请求头、本地路径和运行字段时另建公开副本。MKV 仅处理可核实的采集元数据附件和关联 CRC，等长替换、复查，按读取范围生成副本，不转码。已识别的相册编辑记录清除本地路径。按内容寻址的图片使用公开字节摘要重新登记并联动更新对象路径。所有这些改动标记为脱敏，私有原件不变。无法确定的内容继续阻断。
- 公开检查只覆盖受支持格式的可识别元信息和文本。画面、声音、图中可见文字、权利状态等仍需单独审阅。通过本地检查不自动取得分发许可。
- 本地基线会同时保留全部新卷，先核对审计的卷大小上界和目标盘余量。卷按角色分别生成，默认视频 1,536 MiB、音频 512 MiB、图片 256 MiB，正文和登记等 64–128 MiB。实际卷上限 1,900 MiB，本版所有附件合计不超过 900 个。临时工作空间另需容纳脱敏文本及增量所需的父版本结构化文件。容量不足时缩小**验收样本**或另选足量介质，不能删除原件腾空间。

### 增量与撤回

```powershell
$next = "archive-delta-2026.12.29"
python -B archive.py audit --downloads $source --work $work --store $store --parent $tag --include "../../work/added.json"
python -B archive.py build --downloads $source --work $work --store $store --parent $tag --tag $next --include "../../work/added.json"
```

指定最近登记的父版本。增量继承未交付的路径，复用同一角色、长度与摘要的既有成员。只改关系时可以不新增数据卷。没有变化时返回 `unchanged`，保留原登记。增量重新读取父版本的结构化登记与正文以核对跨文件关系，不需要父版本音视频原件。引用历史卷时检查存在及长度，完整保全前还须核验卷摘要。

明确撤回时用 `--withdraw` 提供文件键数组，撤回项必须存在于父快照，不能同时交付。仅撤回时另给 `--include` 一个空数组。该操作只改变新快照中的可见集合，旧卷与旧版本不改写。中断后若发现存储锁或同名未登记目录，先核对活动写入者和实际文件，程序不会擅自覆盖。

## 本机发布演练

本节只在 `127.0.0.1` 上模拟 Releases。程序不接收外部服务地址，不读取账号、令牌、Cookie 或代理配置。写请求之前先确认该端口提供本项目模拟协议。临时下载链接只在请求期间使用，跨源跳转被拒绝。模拟器不提供真实 GitHub 的权限隔离，管理接口也只供本机受信任的演练环境使用。请仅用已通过公开检查的本地样本。

### 运行一次草稿和公开演练

在第一个终端启动模拟器。使用空目录或该模拟器此前创建的专用目录。模拟器将附件分块保存到本地 SQLite，所需空间至少包括全部待演练的附件和数据库开销。Ctrl+C 停止，重启时继续使用相同根目录和新打印的端口。

```powershell
python -B tests/mock_releases.py --root ../../work/simulator
```

在第二个终端操作。将 `$tag` 指向已生成的本地基线，`$port` 换成模拟器打印的数值。下例的 40 位标识仅为未提交样本的模拟提交号。若版本已固定程序提交号，须与清单保持一致。

```powershell
$port = 49152
$store = "../../work/store"
$state = "../../work/rehearsal"
$tag = "archive-base-2026.12.28"
$revision = "4" * 40
$batch = @("--port", $port, "--store", $store, "--state", $state, "--tag", $tag, "--revision", $revision)
python -B archive.py simulate-upload @batch
python -B archive.py simulate-upload @batch --promote
```

第一条命令停在 `draft`。第二条才模拟公开，匿名核对清单、附表和所有引用卷，实际抽取并验证一个文件，再登记到 `$state/catalog/releases.json`。增量须从已登记父版本继续，仅上传本版新增卷及本版清单附件。变更标签时重新生成 `$batch`。原始本地存储中的索引与演练推荐索引相互独立。没有 Git 提交、推送或线上发布操作。

### 独立读者按需取回

读者只需端口、版本、从可信来源保留的清单 SHA-256 和输出目录。下例用本机演练登记模拟可信入口。读者本身无需 `$store`、`$state` 或本地历史卷。

```powershell
$entry = (Get-Content "$state/catalog/releases.json" -Raw -Encoding utf8 | ConvertFrom-Json).versions[-1]
$read = @("--port", $port, "--tag", $entry.tag, "--digest", $entry.sha256, "--output", "../../work/reader")
python -B archive.py simulate-fetch @read --id BV1ZA411H7oy_p2 --type audio --plan
python -B archive.py simulate-fetch @read --id BV1ZA411H7oy_p2 --type audio
python -B archive.py simulate-fetch @read --all
```

`--plan` 只读取快照元数据，不下载数据卷，不创建目标目录。筛选条件与离线恢复相同。`metadata_bytes` 统计清单和两张表，`transfer_bytes` 统计本次读取的数据卷正文，`received_bytes` 为两者之和，均不含 HTTP 头和重定向开销。

未压缩卷按成员位置请求。只有起点、终点、总长和实际长度都吻合的 206 响应才会写入选定段。200 回退使用同一响应完整落盘并核对卷摘要，再按原位置写入。压缩卷总是整卷校验。`range_volumes` 只证明选定数据的摘要通过，`verified_volumes` 表示整卷已核对。预览同时列出必要缓存 `cache_bytes` 和最坏情况下的单卷缓存 `fallback_cache_bytes`。保留空间不足时暂停。

### 如何从故障继续

| 观察到的状态 | 同一计划如何继续 |
|---|---|
| 上传中断或应答丢失 | 重跑相同命令。先分页读完附件，对照名称、上传状态、长度和 SHA-256。摘要缺失时回读附件。已经确认的附件复用，确实缺失的卷从头上传 |
| 进度丢失 | 保留版本、提交号、原始样本库和模拟服务数据。程序基于计划摘要、父版本和现有附件核对。空草稿无法证明归属或同名异内容时停止 |
| 已公开、未登记 | 上一推荐版本保持不变。处理故障后重跑同一条带 `--promote` 的命令，重新匿名核验并补登记。禁止换标签重发 |
| 读者下载中断 | 重跑原命令，重新解析稳定入口。校验通过的成品和跨卷已完成段可复用。被截断的段从该段开头重取，临时链接不写入进度 |
| 附件未完成、多余、父版本发生变化或文件冲突 | 核对原计划及实际内容。程序不会自动删除、替换或越过冲突 |

`$state/progress/<tag>.json` 记录计划摘要、提交标识、父版本、清单及文件表摘要、模拟发布 ID、各附件 ID 与核验结果。受摘要固定的文件表提供完整分段信息。维护目录由单一进程独占，进程退出时系统释放锁。上传以整卷为重试单位，下载以校验通过的段为续传单位。

## 正式分发

仅维护者在取得本次发布授权、核实本地 `verified.json` 和 `frozen.json` 后运行。下列命令会实际上传并正式公开该版本的全部资料。

```powershell
python -B distribute.py ../../work/baseline --publish $digest
```

同一工作区重复执行会核对同一版本的远端附件。已确认的卷无需重传，缺摘要时回读核实，异常附件不自动删除或覆盖。公开后匿名恢复独立音乐，生成用于登记的目录与版本索引。只提交审阅后的公开目录及索引，整个工作区必须留在 Git 之外。

## 开发与验证

在本目录执行 `python -B -m unittest discover -s tests -v`。测试在隔离目录中构造数据。真实目录验收需单列盘点、抽样字节往返、索引重建和整库校验的范围。

`ingest.py` 接收文件，`privacy.py` 检查公开副本，`relations.py` 识别作品关联。`manifest.py` 和 `package.py` 生成快照与数据卷，`restore.py` 负责选择与恢复，`catalog.py` 负责浏览和检索。旧版本的采集、转写、润色和发布程序都不参与本项目。
