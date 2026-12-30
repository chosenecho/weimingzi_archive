# 非音视频资料验收

## 基线 · 2017-12-14 ~ 2026-12-26

[非音视频资料基线](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-base-2017.12.14-2026.12.26) · [SQLite 目录](https://github.com/chosenecho/weimingzi_archive/releases/download/archive-base-2017.12.14-2026.12.26/catalog.sqlite) · [分包清单](https://github.com/chosenecho/weimingzi_archive/releases/download/archive-base-2017.12.14-2026.12.26/MANIFEST.json) · [附件校验和](https://github.com/chosenecho/weimingzi_archive/releases/download/archive-base-2017.12.14-2026.12.26/SHA256SUMS.txt)

## 交付范围

资料日期按本批可核实的作品发表日期统计，范围为 **2017-12-14 ~ 2026-12-26**。最早的投稿和动态在 2017-12-14，最新的投稿在 2026-12-21，最新的动态在 2026-12-26。评论、计数等随对应资料保留采集时的快照。 公开目录中共 4,729 个作品条目有明确发表日期。GitHub 实际发布于 2026-12-30。

独立基线 `archive-base-2017.12.14-2026.12.26` 仅包含非音视频资料。13 个 ZIP 中共 24,893 份文件，解压后 4,299,484,560 字节。加上 SQLite 目录、逐件清单、分包清单和校验和，共 17 个发布附件，下载量 3,092,002,349 字节。GitHub 生成的源码归档另计。

| 目标 | 文件数 | 收录范围 |
| --- | ---: | --- |
| 哔哩哔哩 `bili_23191782` | 24,334 | 1,735 个 BV 的配套资料、2,811 条动态、71 篇专栏、主页、独立音乐的文字与封面、共用附件 |
| YouTube `yt_wujixuanshi` | 559 | 112 个视频的配套资料、评论状态和 1 条社区帖 |

2,010 份字幕、2,031 份弹幕、5,836 份评论文件按实际文件数统计。同一作品可能含多份文件。独立评论 JSON 与配套 Markdown 分开计数。上游在评论中明确提供的载体优先于评论区编号。

## 字节与路径核对

1. 对照上游交付逐件核对，排除 4,285 个视频和音频文件。公开包保留 22,729 份原样文件和 2,164 份公开副本，分别按实际分发内容计算摘要。公开副本移除本机环境、临时请求等信息，并同步更新受影响的图片登记。
2. 在空目录解压全部 ZIP。逐项检查成员路径、实际类型、长度、SHA-256 与分包名，并与 `catalog.sqlite` 和 `CHANGES.jsonl` 逐件对照。核对数据库完整性、外键和文件归属。
3. 按目录中的交付路径将本批资料取回另一个空目录，逐件比对公开副本的相对路径及 SHA-256。只取回 `BV1ZA411H7oy` 第二分 P 的字幕时，可独立定位并重复核对同一文件。
4. 归档程序的 27 项隔离测试包含单文件补件、分 P、评论归属、同名冲突、重复接收、中断重试、文件损坏、链接保护、读锁释放和公开目录的本地追加。

## 摘要锚点

| 附件 | SHA-256 |
| --- | --- |
| `catalog.sqlite` | `a171c706fad363561151a89f08faf1943b422ca1b8119579c6268ae6d3143681` |
| `CHANGES.jsonl` | `9d20b058879f29870b63682ec0a03696e6023520859452eba177657bbc25a185` |
| `MANIFEST.json` | `800ab1865ffb0496dcf761c2533bb4d38293caa5ea00160e10f99f6c8824b6bb` |
| `SHA256SUMS.txt` | `21587c1fd16a228b94faf2139999bc1b6879534efcfa258b10e7e439b9b55ded` |

每个 ZIP 的摘要见 `SHA256SUMS.txt`。目录中的文件摘要对应解压后的公开文件。

## 从公开基线恢复及首次增量

首次部署以 [biliyt-archiver 的 main 提交 ce3a5ff](https://github.com/chosenecho/biliyt-archiver/commit/ce3a5ff05d1350b80e97f01da3c978d6d9f02af6) 运行 B 站采集。逐页核对 2,817 条可见动态、71 篇专栏和 1,694 个可见 BV。基线以外的 6 条可见动态已收录。另核验并接收 19 条已保留的上游动态原件。基线中未在本次列表出现的 41 个 BV 继续留存。

基线的评论 JSON 可重建 2,809 个不同的评论区编号。按类型和编号核对后，27 组在新目录中以独立文件出现的已有评论区没有重复计入补件。YouTube 另行比对了频道视频和直播列表与此前的候选清单，未发现新增编号。ECS 只启用 B 站采集。

| 公开批次 | 实际内容 | 附件数 | 附件字节 |
| --- | --- | ---: | ---: |
| [历史补件 · 2026-11-24 ~ 2026-12-26](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.11.24-2026.12.26) | 16 条动态及其评论共 64 份、335 组主页快照共 670 份、1 张封面和 1 张主页图片 | 5 | 32,060,092 |
| [增量 · 2026-12-27 ~ 2026-12-30](https://github.com/chosenecho/weimingzi_archive/releases/tag/archive-delta-2026.12.27-2026.12.30) | 9 条动态及其评论共 36 份、4 张图片、3 份主页文件和 4 份图片登记表 | 5 | 33,213,171 |

两次发布均核对了 GitHub 公开附件的文件名、大小和 SHA-256。按基线、补件、增量的顺序，从公开链接重新下载 27 个附件，向空目录依次解压 15 个 ZIP。最新目录中有 25,669 份当前文件，另有 7 份保留旧版。合计 25,676 份文件、4,307,535,255 字节，整库核对损坏 0 份、未登记 0 份。最新目录的 SHA-256 为 `4b2b21d82b2683cf377bc58fbed1d363d5e7eea514df9fb0ffef53257401fb68`。

按上游原路径向独立空目录取回 25,669 份当前文件，共 4,305,867,762 字节。重复取回时逐件核对目标文件，全部复用，无需再次复制。

归档程序 35 项隔离测试通过。第二次实际采集只更新了主页，打包服务没有生成新批次。[历史补件发布](https://github.com/chosenecho/weimingzi_archive/actions/runs/52734632100)、[首批增量发布](https://github.com/chosenecho/weimingzi_archive/actions/runs/52734949311) 和 [空队列复查](https://github.com/chosenecho/weimingzi_archive/actions/runs/52735443907) 均通过。空队列未生成 Release。
