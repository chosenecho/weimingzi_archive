# 维护手册

归档命令在仓库的 `archive/` 下运行。使用 Python 3.10+ 标准库即可。以下示例中 `../downloads` 包含平台目录，`../library` 包含 `catalog.sqlite` 和 `馆藏/`。交付根、馆藏根和输出根应相互独立。

## 使用公开资料

从 [GitHub Releases](https://github.com/chosenecho/weimingzi_archive/releases) 下载同一标签的 `catalog.sqlite` 和所需 ZIP。把 ZIP 解压到放置数据库的目录，保留包内的 `馆藏/` 路径。不同分包共用上层目录，每个文件只在一个包内。只下载部分资料时按作品或角色核对。完整核对需要全部 ZIP。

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
