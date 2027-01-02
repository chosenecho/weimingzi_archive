# 文件布局与目录字段

```text
library/
  catalog.sqlite
  .writer
  馆藏/
    bilibili/bili_23191782/
      视频/BV…/
        <原文件名>
        P2/<原文件名>
        评论/1-<aid>.json
      动态/<id_str>/dynamic.json
      动态/<id_str>/images/<原文件名>
      专栏/cv<id>/article.md
      音乐/au<id>/<原文件名>
      主页/bili_23191782/<原相对路径>
      共用附件/comment_images/<原相对路径>
    youtube/yt_wujixuanshi/
      视频/<视频 ID>/<原文件名>
      社区帖/<帖子 ID>/post.json
```

上图仅展示存在对应交付时的位置。下划线分 P 后缀只对 B 站完整 ID 生效，无后缀的视频不自动算作 P1。YouTube ID 整体使用。目录名中的短摘要只用于防冲突，核对字节使用完整 SHA-256。`.writer` 是单写锁占位，文件存在不代表仍在写入。

B 站独立评论包及配套 Markdown 按包内 `carrier_kind` 和 `source_url` 已明确给出的作品标识存放。动态也可能共用视频或音乐的评论区编号。包内明确写明归属动态时，编号不会把它改分到视频或音乐。旧包无明确载体时只使用可核对的编号，无法确定的文件单列，不访问链接。

同一馆藏位置已被占用时，在相应目录内增加 `同名/<区分码>/` 后保留原文件名。目录为了按作品查找而重新排放。原文中的相对引用仍按交付时的路径书写，使用这些引用时可按原布局取回相关材料。

## SQLite

| 对象 | 含义 |
| --- | --- |
| `works` | `platform, target_id, kind, code` 共同定位一个作品或附件组。附带可得的标题、日期和 B 站 aid。标题和时间不能用作唯一键。 |
| `files` | `platform, target_id, source_path, sha256` 唯一。`source_path` 相对目标根，`stored_path` 相对馆藏根。`part, role, language` 描述文件归属。`size` 是原始字节数。 |
| `inventory` | 日常查询视图。只列每个交付键当前指向的文件，连同作品标题、日期、位置、校验与存放方式。 |

`storage` 取 `copy` 或 `link`，指接收时使用的方式。`source_stamp` 和 `stored_stamp` 用于快速判断，`folded` 防止 Windows 路径冲突。`warning` 非空表示需要人工留意识别结果。重交同一路径的不同内容时，原行保留为 `current=0`，可从 `files.stored_path` 直接找到。`current` 只描述最近接收的文件，不推断平台状态。

```sql
SELECT part, role, language, stored_path, size
FROM inventory
WHERE platform = 'bilibili' AND kind = 'video' AND code = 'BV1ZA411H7oy'
ORDER BY part, role, stored_path;

SELECT platform, target_id, source_path, stored_path, sha256
FROM files WHERE current = 0 OR warning <> '';
```

直接打开 `catalog.sqlite` 即可查询。路径采用 `/` 分隔。文件内容不写入数据库，不需要把字幕、正文或评论重新解析成业务表。

## 公开资料分包

发布版 SQLite 沿用相同的两张表和一个视图。公开版的 `files` 和 `inventory` 额外提供 `asset` 字段，记录包含该文件的 ZIP 名称。后续本地补入的文件该字段为空。发布时清空 `source_stamp` 和 `stored_stamp`，保留公开副本的长度与 SHA-256。

```sql
SELECT DISTINCT asset FROM inventory
WHERE platform = 'bilibili' AND code = 'BV1ZA411H7oy' AND part = 'P2';
```

每个 ZIP 可单独解压，包内根目录为 `馆藏/`。`MANIFEST.json` 列出范围、文件数、各包大小和摘要。`CHANGES.jsonl` 为本批逐文件清单，独立基线的每行均为新增。`SHA256SUMS.txt` 覆盖其余附件。数据库中的文件摘要对应解压后的实际字节。

增量 ZIP 只装本批文件，目录覆盖截至本批的全部登记。增量清单中 `base` 指向基线，`parent` 指向上一批，`sequence` 从 1 开始递增。`date_range.start` 和 `date_range.end` 表示本批作品的起止日，随附的主页快照保留采集时间且不扩大范围，允许与先前批次重叠。附件没有独立日期时，逐件清单的 `date` 可以为空。

同一路径接收新内容时，原文件的 `current` 变为 0，仍保留原分包名和馆藏路径。`inventory` 只显示当前记录。对分批采集的共用图片，按各批登记表查找相应图片。以下查询可列出各份登记表及分包。

```sql
SELECT source_path, current, asset, stored_path
FROM files
WHERE role = 'registry' AND code IN ('comment_images', 'card_images')
ORDER BY source_path, current DESC, asset;
```

历史批次合并时，清单中的 `ordered_versions: true` 表示同一来源键可能包含多个版本。`CHANGES.jsonl` 按原交付顺序排列，每个版本使用独立的 `stored_path`，同一键仅最后一条为本批结束时的当前版本。按顺序重放全部行，使用 `files` 核对完整历史，使用 `inventory` 查询当前版本。未标记的增量仍要求每个来源键只出现一次。

## ASR 增量附件

标签为 `asr-delta-YYYY.MM.DD-YYYY.MM.DD`，日期取本批原视频在北京时间的最早与最晚发布日期。同区间另有新批次时才追加 `-r2` 等序号。

每批有三个 tar.gz 分包。文字包提供 TXT 和 SRT，逐词包提供含分段与词时间的 JSON，数据库包提供本批 SQLite 索引。解到同一目录后，文件位于 `data/transcripts/bili_23191782/<video_id>/`，索引位于 `data/db/deltas/`。索引表 `media_items` 用 `source_group` 和 `video_id` 标识成品，多分 P 保留 `_pN`。数据库只含本批，不能覆盖基线库。

`MANIFEST.json` 登记基线、上一标签、批次序号与包摘要。`CHANGES.jsonl` 逐条登记文件大小及 SHA-256。`SHA256SUMS.txt` 校验其余五件附件。

新增量使用清单版本 3。每个作品目录内保留上游文件名及原始字节，允许不同分 P 使用相同文件名。`CHANGES.jsonl` 从采集记录取得 `pub`、`title` 和 `duration_sec`，后者为作品时长。清单版本与转录文档版本相互独立。档案库不定义转录字段、时间单位或对齐方式。历史基线保持原状。
